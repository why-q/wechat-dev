"""Server-rendered RBAC librarian, administrator, and preset-review dashboards."""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
import csv
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.policy import default as email_default_policy
from functools import lru_cache
import hashlib
import hmac
import inspect
import io
import json
import logging
import math
import os
from pathlib import Path
import quopri
import re
import sqlite3
import stat
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from . import cas, dashboard_backup
from .articles import ArticleArchiveError
from .asset_restore import (
    acknowledge_corpus_index_rebuild,
    finish_asset_restore,
    request_corpus_index_rebuild,
    mark_asset_restore_rollback,
    restore_backup_asset_targets as _restore_backup_asset_targets,
    stage_asset_restore,
    write_validated_backup_assets as _write_validated_backup_assets,
)
from .assets_migration import (
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
    resolve_runtime_root,
)
from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    RESERVED_BOOTSTRAP_USERNAMES,
    DashboardPrincipal,
    SSOUsernameError,
    StaffRosterError,
    VerifiedDashboardCredentials,
    generate_session_token,
    hash_session_token,
    normalize_permissions,
    parse_staff_roster,
    valid_password,
    valid_username,
)
from .dashboard_announcements import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    ANNOUNCEMENT_RESULT_NOTICES,
    VALID_ANNOUNCEMENT_FILTERS,
    render_announcements_page,
    render_librarian_announcement_trigger,
)
from .dashboard_charts import render_admin_overview
from .dashboard_chat import CHAT_CSS, CHAT_DIALOG, CHAT_SCRIPT, CHAT_SCRIPT_SHA256
from .dashboard_controls import ACTION_DIALOG_SCRIPT, action_dialog
from .dashboard_eval import EVAL_EXTRA_CSS, render_eval_workbench
from .dashboard_flow import (
    FLOW_EXTRA_CSS,
    FLOW_FEED_PATH,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
    build_flow_feed_payload,
    render_flow_radar_panel,
)
from .dashboard_inbox import (
    PAGE_SIZE,
    format_inbox_history_payload,
    format_utc8_short,
    normalize_page_size,
    render_inbox,
)
from .dashboard_learned import (
    LEARNED_EXTRA_CSS as _LEARNED_EXTRA_CSS,
    LEARNED_RESULT_NOTICES as _LEARNED_RESULT_NOTICES,
    render_learned_rules_page,
)
from .dashboard_staff_feedback import (
    STAFF_FEEDBACK_RESULT_NOTICES,
    STAFF_FEEDBACK_SCRIPT,
    STAFF_FEEDBACK_SCRIPT_SHA256,
    VALID_STAFF_FEEDBACK_CATEGORIES,
    VALID_STAFF_FEEDBACK_CATEGORY_FILTERS,
    VALID_STAFF_FEEDBACK_STATUSES,
    VALID_STAFF_FEEDBACK_STATUS_FILTERS,
    render_staff_feedback_page,
)
from .learned_rules import (
    EDITABLE_BUILTIN_TEMPLATE_IDS,
    VALID_LEARNED_TARGET_KINDS,
    build_preset_alias_owner_map,
    build_target_template_registry,
    parse_target_key,
    validate_exact_candidate,
)
from .dashboard_librarian import (
    render_librarian_emergency_banners,
    render_librarian_queue_panel,
    render_librarian_workbench,
)
from .dashboard_logs import (
    DEFAULT_LOG_EXPORT_LIMIT,
    LOGS_EXTRA_CSS,
    LOGS_SCRIPT,
    LOG_WINDOW_SECONDS,
    VALID_LOG_EXPORT_FORMATS,
    VALID_LOG_PAGE_SIZES,
    build_log_export_filename,
    format_logs_export,
    render_admin_logs_page,
    serialize_log_item,
)
from .dashboard_models import CUSTOM_PROVIDER_SENTINEL, MODELS_EXTRA_CSS, render_models_config_page
from .dashboard_monitor import (
    MONITOR_EXTRA_CSS,
    MONITOR_SCRIPT,
    render_admin_monitor_page,
)
from .dashboard_pages import (
    render_account_password_page,
    render_admin_users_page,
    render_login_page,
    render_presets_review_page,
    render_staff_department_page,
)
from .dashboard_rag import (
    HIGH_RISK_FILTER_CATEGORIES,
    RAG_DOCS_EXTRA_CSS,
    RAG_DRAWER_SCRIPT,
    VALID_EXPORT_SCOPES,
    VALID_RAG_TABS,
    VALID_UPLOAD_LAYERS,
    FilterEvalUnavailable,
    MarkdownEditConflictError,
    build_assets_export_zip,
    classify_markdown_asset_layer,
    default_corpus_starter_markdown,
    default_filter_rule_starter_markdown,
    default_preset_starter_markdown,
    default_template_starter_markdown,
    delete_staged_markdown_file,
    delete_staged_markdown_files,
    ensure_filters_dir_initialized,
    load_rag_document_inventory,
    markdown_edit_revision,
    read_corpus_markdown_file,
    read_preset_markdown_by_id,
    read_staged_markdown_file,
    render_admin_rag_page,
    render_corpus_markdown_editor_page,
    render_filter_rule_editor_page,
    render_policy_markdown_editor_page,
    render_preset_markdown_editor_page,
    render_prompt_markdown_editor_page,
    render_staged_markdown_editor_page,
    render_template_markdown_editor_page,
    default_policy_starter_markdown,
    default_prompt_starter_markdown,
    run_filter_eval_regression,
    save_edited_preset_markdown,
    save_edited_staged_markdown_file,
    save_uploaded_markdown_files,
    unpack_asset_upload_entries,
    validate_corpus_markdown,
    validate_preset_for_create_or_import,
    validate_preset_markdown,
    validate_staged_markdown,
)
from .db import (
    HistoryClearCleanupPending,
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
    INBOX_FILTER_ALL,
    IgnoreConfirmationRequired,
    LastActiveAdminError,
    StaleIgnoreConfirmation,
    SupportStore,
    normalize_inbox_filter,
)
from .eval_schema import (
    EvalCase,
    EvalFixture,
    EvidenceRef,
    validate_eval_cases,
)
from .eval_workspace import EvalWorkspace, eval_case_bank_lock, eval_seed_cases_path
from .filters import FEEDBACK_RECEIVED_REPLY
from .filter_rules import (
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    FilterRuleCatalog,
    delete_filter_rule_file,
    reset_filter_rule_to_default,
    save_filter_rule_markdown,
    test_filter_message,
    toggle_filter_rule_enabled,
    validate_filter_rule_markdown,
)
from .knowledge import _is_explicit_file_config_active
from .llm_client import UnifiedModelRouter
from .media import (
    ALLOWED_INBOUND_IMAGE_MIMES,
    MAX_IMAGE_BYTES,
    STAFF_FEEDBACK_MAX_ATTACHMENTS,
    STAFF_FEEDBACK_MAX_TOTAL_BYTES,
    STAFF_FEEDBACK_MAX_VIDEOS,
    MediaValidationError,
    StaffFeedbackMediaStore,
    detect_image_mime,
    detect_video_mime,
    finish_pending_uploads,
    is_safe_staff_feedback_storage_name,
    is_safe_storage_name,
    sanitize_attachment_display_name,
    validate_image_bytes,
)
from .model_config import CANONICAL_SLOTS, SLOT_PRESET_WORKFLOW, SLOT_RAG_EMBEDDING, ModelRegistry
from .monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    SERVICE_SPECS_BY_KEY,
    ServiceMonitor,
)
from .notifications import (
    NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256,
    render_notification_sidebar_control,
    render_notification_toast_region,
)
from .policies import (
    REQUIRED_SYSTEM_POLICY_IDS,
    PolicyCatalog,
    SiteBrandingConfig,
    delete_policy_file,
    reset_system_policy_to_default,
    save_policy_markdown,
    validate_policy_markdown,
)
from .preset_workflow import (
    DETERMINISTIC_AUDIT_SUGGESTION,
    MAX_REVISION_NOTE_CHARS,
    audit_preset_for_publish,
    deterministic_preset_guardrails,
    generate_preset_proposal,
    make_preset_llm_fn,
    maybe_scan_preset_draft,
    preset_pii_and_oneoff_guardrails,
)
from .presets import (
    PresetCatalog,
    delete_dynamic_preset,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
    write_dynamic_preset,
)
from .prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    PromptCatalog,
    delete_prompt_file,
    reset_system_prompt_to_default,
    save_prompt_markdown,
    validate_prompt_markdown,
)
from .rag_pipeline import RagPromotionManager, VALID_CORPUS_MOVE_TARGETS, VALID_PROMOTE_TARGETS, _lock_corpus_writes
from .responder import UNKNOWN_SCOPE_TEMPLATE_REPLY, VAGUE_COMPLAINT_REPLY
from .runtime_logs import VALID_LOG_LEVELS, log_info, log_warning, normalize_component
from .shared import atomic_write_text, env_bool, escape_html, render_notice_html
from .templates import (
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    TemplateCatalog,
    delete_template_file,
    reset_system_template_to_default,
    save_template_markdown,
    validate_template_markdown,
    write_template_file,
)

_SESSION_COOKIE_NAME = "library_dashboard_session"
_SESSION_TTL_SECONDS = 12 * 3600
_SSO_COOKIE_NAME = "__Host-library_dashboard_sso"
_SSO_TTL_SECONDS = 300
_SSO_CALLBACK = "/dashboard/login/sso/callback"
_STAFF_ACCESS_PATH = "/dashboard/account/access"
_STAFF_DEPARTMENT_PATH = "/dashboard/account/department"
_LOGIN_ANNOUNCE_COOKIE_NAME = "library_dashboard_login_announce"
_LOGIN_ANNOUNCE_TTL_SECONDS = 120
_THEME_COOKIE_NAME = "library_dashboard_theme"
_PAGE_SIZE_COOKIE_NAME = "library_dashboard_page_size"
_THEME_TTL_SECONDS = 365 * 24 * 3600
_VALID_THEMES = frozenset({"system", "light", "dark"})
_MAX_REPLY_UTF8_BYTES = 1800
_MAX_REPLY_IMAGES = 5
_MAX_REPLY_MULTIPART_BYTES = 52 * 1024 * 1024
_MAX_STAFF_FEEDBACK_MULTIPART_BYTES = 84 * 1024 * 1024
_STAFF_FEEDBACK_RATE_LIMIT_MAX = 10
_STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS = 300.0
_LOGGER = logging.getLogger("uvicorn.error")
CLEAR_HISTORY_CONFIRM_PHRASE = "我明白此操作不可逆，确认清空全部历史记录"
VALID_FEEDBACK_EXPORT_FORMATS = frozenset({"md", "csv"})
_UTC8 = timezone(timedelta(hours=8))
_FEEDBACK_EXPORT_STATUS_LABELS = {
    "recorded": "已记录",
    "open": "待阅",
    "new": "待阅",
    "pending": "待阅",
    "reviewed": "已阅",
    "closed": "已处理",
    "resolved": "已处理",
}

_ADMIN_USERS_SCRIPT = """document.getElementById('staff-roster')?.querySelector('[role="alert"]')?.closest('dialog').showModal();
const userSearch = document.getElementById('user-search');
if (userSearch) {
    const rows = Array.from(document.querySelectorAll('.user-row'), row => [row, row.textContent.toLowerCase()]);
    userSearch.addEventListener('input', function() {
        const term = userSearch.value.trim().toLowerCase();
        let matches = 0;
        for (const [row, text] of rows) {
            row.hidden = !text.includes(term);
            if (!row.hidden) matches++;
        }
        document.getElementById('user-count').textContent = `共 ${matches} 个账号`;
    });
}
document.addEventListener('click', function(event) {
    const trigger = event.target.closest('.user-row, .user-list-head button');
    if (trigger) {
        const dialog = document.getElementById(trigger.getAttribute('aria-controls'));
        dialog.showModal();
        dialog.scrollTop = 0;
        dialog.addEventListener('close', function() {
            dialog.querySelectorAll('form').forEach(form => form.reset());
            dialog.querySelectorAll('details').forEach(section => section.open = false);
        }, {once: true});
    } else if (event.target.closest('[data-user-close]')) {
        event.target.closest('dialog').close();
    }
});"""
_USERS_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_ADMIN_USERS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_ADMIN_ALLOWLIST_SCRIPT = (
    "(function(){"
    "var a=document.getElementById('allowlist-select-all');"
    "var b=[].slice.call(document.querySelectorAll('.allowlist-check'));"
    "var c=document.getElementById('selected-count');"
    "var d=document.getElementById('batch-remove-details');"
    "if(a&&b.length){"
    "function s(){"
    "var n=b.filter(function(x){return x.checked;}).length;"
    "a.checked=n===b.length;"
    "a.indeterminate=n>0&&n<b.length;"
    "if(c)c.textContent=n?' ('+n+')':'';"
    "if(d&&!n)d.removeAttribute('open');"
    "}"
    "a.addEventListener('change',function(){b.forEach(function(x){x.checked=a.checked;});s();});"
    "b.forEach(function(x){x.addEventListener('change',s);});"
    "s();"
    "}"
    "var tf=document.getElementById('triage-filter-bar');"
    "if(tf){"
    "var btns=[].slice.call(tf.querySelectorAll('.triage-filter-btn'));"
    "var rows=[].slice.call(document.querySelectorAll('.triage-item'));"
    "btns.forEach(function(btn){"
    "btn.addEventListener('click',function(){"
    "var mode=btn.getAttribute('data-filter')||'all';"
    "btns.forEach(function(x){x.setAttribute('aria-pressed',x===btn?'true':'false');});"
    "rows.forEach(function(r){r.hidden=(mode==='abnormal'&&r.getAttribute('data-abnormal')!=='1');});"
    "});"
    "});"
    "}"
    "var hc=document.getElementById('history-clear-check');"
    "var hp=document.getElementById('history-clear-phrase');"
    "var hs=document.getElementById('history-clear-submit');"
    "var hh=document.getElementById('history-clear-hint');"
    "if(hc&&hp&&hs){"
    "var exp=hp.getAttribute('data-expected')||'';"
    "function sc(){"
    "var ok=Boolean(hc.checked&&exp&&hp.value.trim()===exp);"
    "hs.disabled=!ok;"
    "if(hh){hh.textContent=ok?'确认语句已匹配，可以执行清空。':'请先勾选确认项并完整输入确认语句';hh.classList.toggle('is-ready',ok);}"
    "}"
    "hc.addEventListener('change',sc);"
    "hp.addEventListener('input',sc);"
    "sc();"
    "}"
    "})();"
)
_ADMIN_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_ADMIN_ALLOWLIST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_LIBRARIAN_TABS_SCRIPT = (
    "(function(){"
    "var nav=null,grid=null,ib=null,ubWrap=null,q=null,fb=null,cl=null,psCtrl=null;"
    "var queueDirty=false;"
    "var queuePageKeys=['cases_page','emergency_page','closed_page'];"
    "function queryDom(){"
    "nav=document.querySelector('.view-tabs');"
    "grid=document.querySelector('.dashboard-grid');"
    "ib=document.getElementById('inbox');"
    "ubWrap=document.getElementById('urgent-banners');"
    "q=grid?grid.querySelector('.panel--queue-main'):null;"
    "fb=document.getElementById('feedback');"
    "cl=grid?grid.querySelector('.panel--recent-closed'):null;"
    "psCtrl=document.querySelector('.page-size-control');"
    "}"
    "function bindViewTabs(){"
    "if(!(nav&&grid&&q&&ib&&fb)||nav._libTabsBound)return;"
    "nav._libTabsBound=true;"
    "var links=[].slice.call(nav.querySelectorAll('a[href]'));"
    "function getView(href){"
    "try{var u=new URL(href,location.href);return u.searchParams.get('view')||'all';}catch(e){return 'all';}"
    "}"
    "function applyView(v){"
    "if(!(grid&&ib&&fb))return;"
    "var sc=v==='all'||v==='cases',si=v==='all'||v==='inbox',sf=v==='all'||v==='feedback';"
    "var prevSc=q?!q.hidden:false,prevSi=!ib.hidden,prevSf=!fb.hidden;"
    "if(q)q.hidden=!sc;if(cl)cl.hidden=!sc;if(ubWrap)ubWrap.hidden=!sc;ib.hidden=!si;fb.hidden=!sf;"
    "document.querySelectorAll('.urgent-banner').forEach(function(ub){ub.hidden=!sc;});"
    "grid.classList.toggle('dashboard-grid--workbench',v==='all');"
    "[q,ib,fb].forEach(function(el,idx){"
    "var nowVis=idx===0?sc:(idx===1?si:sf);"
    "var wasVis=idx===0?prevSc:(idx===1?prevSi:prevSf);"
    "if(el&&nowVis&&!wasVis){el.classList.remove('view-swap-enter');void el.offsetWidth;el.classList.add('view-swap-enter');setTimeout(function(){el.classList.remove('view-swap-enter');},180);}"
    "});"
    "links.forEach(function(a){"
    "if(getView(a.href)===v){a.setAttribute('aria-current','page');}else{a.removeAttribute('aria-current');}"
    "});"
    "document.querySelectorAll('input[name=\"view\"]').forEach(function(inp){inp.value=v;});"
    "if(sc&&queueDirty&&typeof loadLists==='function'){"
    "queueDirty=false;"
    "loadLists({pageSize:curSize(),explicitSize:false,onlyQueue:true});"
    "}"
    "}"
    "links.forEach(function(a){"
    "a.addEventListener('click',function(e){"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "var u=new URL(a.href,location.href);"
    "copyQueuePages(curSp(),u.searchParams);"
    "if(history.replaceState)history.replaceState(null,'',u.href);"
    "applyView(getView(u.href));"
    "});"
    "});"
    "}"
    "if(!window.fetch||!window.DOMParser){queryDom();bindViewTabs();return;}"
    "var cache=Object.create(null),listsCache=Object.create(null);"
    "var reqId=0,ctrl=null,enterTimer=0,listReqId=0,listCtrl=null,qEnterTimer=0;"
    "function curSp(){return new URLSearchParams(location.search);}"
    "function normFilter(raw){var s=String(raw||'').trim().toLowerCase();return (s==='unreplied'||s==='hide_replied')?s:'all';}"
    "function curFilter(){return normFilter(curSp().get('inbox_filter'));}"
    "function curBefore(){return curSp().get('before')||'';}"
    "function curPage(){return curSp().get('inbox_page')||'';}"
    "function curSize(){"
    "var qs=curSp().get('page_size');if(qs)return qs;"
    "var inp=document.querySelector('.page-size-input');return inp&&inp.value?inp.value:'50';"
    "}"
    "function clampSize(raw){var n=parseInt(String(raw||''),10);if(!isFinite(n))return 50;return Math.max(5,Math.min(100,n));}"
    "function copyQueuePages(from,to){"
    "queuePageKeys.forEach(function(k){var page=from.get(k);if(page&&page!=='1')to.set(k,page);});"
    "}"
    "function syncQueuePages(pages){"
    "if(typeof history==='undefined'||!history.replaceState)return;"
    "var p=curSp(),prev=p.toString();"
    "queuePageKeys.forEach(function(k){"
    "if(typeof pages[k]!=='number')return;"
    "if(pages[k]>1||(p.has(k)&&p.has('focus_case')))p.set(k,String(pages[k]));else p.delete(k);"
    "});"
    "if(pages.show_closed)p.set('show','all');"
    "var qs=p.toString();"
    "if(qs!==prev)history.replaceState(null,'',location.pathname+(qs?'?'+qs:'')+(location.hash||''));"
    "}"
    "function cacheKey(f,b,pg,sz){"
    "var p=curSp();"
    "return [normFilter(f),b||'',pg||'',sz||''].concat(queuePageKeys.map(function(k){return p.get(k)||'';})).join('|');"
    "}"
    "function buildUrls(f,b,pg,sz){"
    "var nf=normFilter(f),sp=curSp(),p=new URLSearchParams();"
    "var v=sp.get('view')||'all',sh=sp.get('show')||'';"
    "var effSz=sz||sp.get('page_size')||'';"
    "if(b)p.set('before',b);"
    "if(v&&v!=='all')p.set('view',v);"
    "if(sh==='all')p.set('show','all');"
    "if(nf!=='all')p.set('inbox_filter',nf);"
    "if(effSz)p.set('page_size',effSz);"
    "copyQueuePages(sp,p);"
    "if(!b&&pg&&pg!=='1')p.set('inbox_page',pg);"
    "var qs=p.toString();"
    "return {"
    "pageUrl:'/dashboard/librarian'+(qs?'?'+qs:''),"
    "fragUrl:'/dashboard/librarian/inbox-fragment'+(qs?'?'+qs:''),"
    "key:cacheKey(nf,b,pg,effSz)"
    "};"
    "}"
    "function syncLinks(f){"
    "var nf=normFilter(f);"
    "document.querySelectorAll('input[name=\"inbox_filter\"]').forEach(function(inp){inp.value=nf;});"
    "var psForm=document.querySelector('.page-size-form');"
    "if(psForm){"
    "var psInp=psForm.querySelector('input[name=\"inbox_filter\"]');"
    "if(nf!=='all'){"
    "if(!psInp){psInp=document.createElement('input');psInp.type='hidden';psInp.name='inbox_filter';psForm.appendChild(psInp);}"
    "psInp.value=nf;"
    "}else if(psInp&&psInp.parentNode){psInp.parentNode.removeChild(psInp);}"
    "}"
    "document.querySelectorAll('.view-tabs a[href],.page-size-presets a[href],.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){"
    "try{"
    "var u=new URL(a.href,location.href);"
    "if(nf!=='all')u.searchParams.set('inbox_filter',nf);else u.searchParams.delete('inbox_filter');"
    "a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));"
    "}catch(e){}"
    "});"
    "}"
    "function syncPageSizeUi(sz){"
    "var s=String(sz);"
    "document.querySelectorAll('.page-size-presets a[data-page-size]').forEach(function(a){"
    "if(a.getAttribute('data-page-size')===s)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current');"
    "});"
    "var inp=document.querySelector('.page-size-input');if(inp)inp.value=s;"
    "document.querySelectorAll('input[name=\"page_size\"]').forEach(function(el){if(el!==inp)el.value=s;});"
    "document.querySelectorAll('.view-tabs a[href],.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){"
    "try{"
    "var u=new URL(a.href,location.href);"
    "if(s==='50')u.searchParams.delete('page_size');else u.searchParams.set('page_size',s);"
    "queuePageKeys.forEach(function(k){u.searchParams.delete(k);});"
    "u.searchParams.delete('inbox_page');u.searchParams.delete('before');"
    "a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));"
    "}catch(e){}"
    "});"
    "}"
    "function syncCount(){"
    "if(!ib||!nav)return;"
    "var sec=ib.querySelector('section[data-inbox-count]');"
    "if(!sec)return;"
    "var cnt=sec.getAttribute('data-inbox-total')||sec.getAttribute('data-inbox-count');"
    "var tab=nav.querySelector('a[href*=\"view=inbox\"] .view-tab-count, a[href*=\"view=inbox\"] .count');"
    "if(tab&&cnt!==null)tab.textContent=cnt;"
    "}"
    "function syncCasesCount(openTotal){"
    "if(!nav||typeof openTotal!=='number'||!isFinite(openTotal))return;"
    "var tab=nav.querySelector('a[href*=\"view=cases\"] .view-tab-count, a[href*=\"view=cases\"] .count');"
    "if(tab)tab.textContent=String(Math.max(0,openTotal));"
    "}"
    "function isPanelBusy(el){"
    "if(!el)return false;"
    "var ae=document.activeElement;"
    "if(el.querySelector('dialog.inbox-operation-dialog[open]')||el.querySelector('.inbox-operations-list:popover-open')||el.querySelector('details.inbox-action-details[open] form[action$=\"/transfer\"]'))return true;"
    "if(ae&&el.contains(ae)&&/^(TEXTAREA|INPUT|SELECT)$/.test(ae.tagName))return true;"
    "var fields=el.querySelectorAll('textarea,input[type=\"text\"],input[type=\"search\"]');"
    "for(var i=0;i<fields.length;i++){if(String(fields[i].value||'').trim())return true;}"
    "var fileInputs=el.querySelectorAll('input[type=\"file\"]');"
    "for(var j=0;j<fileInputs.length;j++){if((fileInputs[j].files&&fileInputs[j].files.length)||String(fileInputs[j].value||'').trim())return true;}"
    "var replyForms=el.querySelectorAll('form.reply-form');"
    "for(var k=0;k<replyForms.length;k++){if(Array.isArray(replyForms[k]._replyImages)&&replyForms[k]._replyImages.length)return true;}"
    "if(el.querySelector('input[type=\"checkbox\"]:checked'))return true;"
    "return false;"
    "}"
    "function captureOpenInbox(root){"
    "var map=Object.create(null);"
    "if(!root)return map;"
    "root.querySelectorAll('details.shadow-send-details[open]').forEach(function(d){"
    "var fm=d.querySelector('form[action]');"
    "if(fm)map[fm.getAttribute('action')||'']=1;"
    "});"
    "root.querySelectorAll('details[data-inbox-toggle-key][open]').forEach(function(d){"
    "var key=d.getAttribute('data-inbox-toggle-key')||'';"
    "if(key)map[key]=1;"
    "});"
    "return map;"
    "}"
    "function restoreOpenInbox(root,map){"
    "if(!root||!map)return;"
    "root.querySelectorAll('details.shadow-send-details').forEach(function(d){"
    "var fm=d.querySelector('form[action]');"
    "if(fm&&map[fm.getAttribute('action')||''])d.open=true;"
    "});"
    "root.querySelectorAll('details[data-inbox-toggle-key]').forEach(function(d){"
    "var key=d.getAttribute('data-inbox-toggle-key')||'';"
    "if(key&&map[key])d.open=true;"
    "});"
    "}"
    "var lastQueueHtml=null,lastInboxHtml=null,lastUrgentHtml=null;"
    "function swapFragment(html,f,silent){"
    "if(!ib)return false;"
    "var openMap=silent?captureOpenInbox(ib):null;"
    "var doc=new DOMParser().parseFromString(html,'text/html');"
    "var node=doc.body&&doc.body.firstElementChild;"
    "if(!node)return false;"
    "while(ib.firstChild)ib.removeChild(ib.firstChild);"
    "ib.appendChild(node);"
    "if(openMap)restoreOpenInbox(ib,openMap);"
    "lastInboxHtml=html;"
    "ib.classList.remove('is-loading');"
    "ib.removeAttribute('aria-busy');"
    "syncLinks(f);"
    "syncCount();"
    "if(!silent){"
    "clearTimeout(enterTimer);"
    "ib.classList.add('inbox-enter');"
    "var curIb=ib;"
    "enterTimer=setTimeout(function(){curIb.classList.remove('inbox-enter');},180);"
    "}"
    "return true;"
    "}"
    "function swapQueuePanel(html,silent){"
    "if(!q||!html)return false;"
    "var doc=new DOMParser().parseFromString(html,'text/html');"
    "var node=doc.body&&doc.body.firstElementChild;"
    "if(!node)return false;"
    "var wasHidden=q.hidden;"
    "q.className=node.className;"
    "while(q.firstChild)q.removeChild(q.firstChild);"
    "while(node.firstChild)q.appendChild(node.firstChild);"
    "lastQueueHtml=html;"
    "q.hidden=wasHidden;"
    "q.classList.remove('is-loading');"
    "q.removeAttribute('aria-busy');"
    "if(!silent){"
    "clearTimeout(qEnterTimer);"
    "q.classList.add('inbox-enter');"
    "var curQ=q;"
    "qEnterTimer=setTimeout(function(){curQ.classList.remove('inbox-enter');},180);"
    "}"
    "return true;"
    "}"
    "function swapUrgentBanners(html,silent){"
    "if(!ubWrap||typeof html!=='string')return false;"
    "if(silent&&isPanelBusy(ubWrap))return false;"
    "if(silent&&lastUrgentHtml===html)return false;"
    "var doc=new DOMParser().parseFromString(html,'text/html');"
    "while(ubWrap.firstChild)ubWrap.removeChild(ubWrap.firstChild);"
    "while(doc.body&&doc.body.firstChild)ubWrap.appendChild(doc.body.firstChild);"
    "lastUrgentHtml=html;"
    "var v=curSp().get('view')||'all';"
    "var sc=v==='all'||v==='cases';"
    "ubWrap.hidden=!sc;"
    "ubWrap.querySelectorAll('.urgent-banner').forEach(function(ub){ub.hidden=!sc;});"
    "return true;"
    "}"
    "function syncShowUi(showAll){"
    "document.querySelectorAll('.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){"
    "try{"
    "var u=new URL(a.href,location.href);"
    "var isAll=u.searchParams.get('show')==='all';"
    "if(isAll===showAll)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current');"
    "}catch(e){}"
    "});"
    "document.querySelectorAll('.view-tabs a[href],.page-size-presets a[href]').forEach(function(a){"
    "try{"
    "var u=new URL(a.href,location.href);"
    "if(showAll)u.searchParams.set('show','all');else u.searchParams.delete('show');"
    "queuePageKeys.forEach(function(k){u.searchParams.delete(k);});"
    "a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));"
    "}catch(e){}"
    "});"
    "var psForm=document.querySelector('.page-size-form');"
    "if(psForm){"
    "var shInp=psForm.querySelector('input[name=\"show\"]');"
    "if(showAll){"
    "if(!shInp){shInp=document.createElement('input');shInp.type='hidden';shInp.name='show';psForm.appendChild(shInp);}"
    "shInp.value='all';"
    "}else if(shInp&&shInp.parentNode){shInp.parentNode.removeChild(shInp);}"
    "}"
    "}"
    "function loadLists(opts){"
    "var sz=clampSize(opts.pageSize);"
    "var onlyQueue=!!opts.onlyQueue;"
    "var sp=curSp(),p=new URLSearchParams();"
    "var v=sp.get('view')||'all',sh=(opts.showClosed!==undefined?(opts.showClosed?'all':''):(sp.get('show')||'')),f=curFilter();"
    "var onlyInbox=!onlyQueue&&v==='inbox';"
    "if(v&&v!=='all')p.set('view',v);"
    "if(sh==='all')p.set('show','all');"
    "if(f!=='all')p.set('inbox_filter',f);"
    "if(opts.explicitSize||sz!==50)p.set('page_size',String(sz));"
    "if(opts.queuePages)copyQueuePages(opts.queuePages,p);"
    "if(onlyQueue){"
    "var ip=curPage(),bf=curBefore();"
    "if(bf)p.set('before',bf);else if(ip&&ip!=='1')p.set('inbox_page',ip);"
    "}"
    "var pageQs=p.toString();"
    "var pageUrl='/dashboard/librarian'+(pageQs?'?'+pageQs:'');"
    "var fp=new URLSearchParams(p);"
    "if(opts.explicitSize)fp.set('page_size',String(sz));"
    "if(onlyQueue)fp.set('only','queue');"
    "else if(onlyInbox)fp.set('only','inbox');"
    "var fragUrl='/dashboard/librarian/lists-fragment'+(fp.toString()?'?'+fp.toString():'');"
    "var key=(onlyQueue?'q|':(onlyInbox?'i|':'all|'))+fp.toString();"
    "if(opts.explicitSize)syncPageSizeUi(sz);"
    "if(opts.showClosed!==undefined)syncShowUi(sh==='all');"
    "if(history.replaceState)history.replaceState(null,'',pageUrl);"
    "listReqId+=1;var myId=listReqId;"
    "if(listCtrl){try{listCtrl.abort();}catch(err){}}"
    "function applyLists(data){"
    "if(!onlyInbox){"
    "syncQueuePages(data);"
    "if(data.queue_html){swapQueuePanel(data.queue_html);queueDirty=false;}"
    "if(typeof data.urgent_html==='string')swapUrgentBanners(data.urgent_html,false);"
    "if(typeof data.open_total==='number')syncCasesCount(data.open_total);"
    "}"
    "if(!onlyQueue&&data.inbox_html){"
    "cache[cacheKey(f,'','',String(sz))]={html:data.inbox_html,ts:Date.now()};"
    "swapFragment(data.inbox_html,f);"
    "}"
    "if(onlyInbox&&opts.explicitSize)queueDirty=true;"
    "syncLinks(f);"
    "}"
    "var hit=listsCache[key];"
    "if(hit&&Date.now()-hit.ts<15000&&!opts.explicitSize){applyLists(hit.data);return;}"
    "if(!onlyInbox&&q){q.classList.add('is-loading');q.setAttribute('aria-busy','true');}"
    "if(!onlyQueue&&ib){ib.classList.add('is-loading');ib.setAttribute('aria-busy','true');}"
    "listCtrl=window.AbortController?new AbortController():null;"
    "var reqOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};"
    "if(listCtrl)reqOpts.signal=listCtrl.signal;"
    "fetch(fragUrl,reqOpts).then(function(res){"
    "if(!res.ok)throw new Error('http '+res.status);"
    "return res.json();"
    "}).then(function(data){"
    "if(myId!==listReqId)return;"
    "listsCache[key]={data:data,ts:Date.now()};"
    "applyLists(data);"
    "}).catch(function(err){"
    "if(err&&err.name==='AbortError')return;"
    "if(myId!==listReqId)return;"
    "if(!onlyInbox&&q){q.classList.remove('is-loading');q.removeAttribute('aria-busy');}"
    "if(!onlyQueue&&ib){ib.classList.remove('is-loading');ib.removeAttribute('aria-busy');}"
    "location.assign(pageUrl);"
    "});"
    "}"
    "function onPsClick(e){"
    "var a=e.target&&e.target.closest?e.target.closest('a[data-page-size]'):null;"
    "if(!a)return;"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "loadLists({pageSize:a.getAttribute('data-page-size'),explicitSize:true});"
    "}"
    "function onCaseClick(e){"
    "var row=e.target.closest('.queue-row,.urgent-banner');"
    "if(!row||handleOperation(e.target)||e.target.closest('dialog,form,a,[popover],button[popovertarget]'))return;"
    "var btn=e.target.closest('button[data-inbox-history-seq]');"
    "if(!btn&&window.getSelection&&String(window.getSelection()).trim())return;"
    "var trigger=btn||row.querySelector('.case-history-trigger');"
    "if(!trigger)return;"
    "var seq=trigger.getAttribute('data-inbox-history-seq')||trigger.getAttribute('data-case-history');"
    "if(seq)openInboxHistory(seq,trigger,{focusReply:!!btn,caseId:row.id.slice(5)});"
    "else openInboxOperation(document.getElementById(trigger.getAttribute('aria-controls')),trigger);"
    "}"
    "function openTargetCase(){"
    "var hash=location.hash||'';"
    "var inboxMatch=/^#inbox-([1-9]\\d*)$/.exec(hash);"
    "if(inboxMatch&&ib&&!(histDlg&&histDlg.open)){"
    "var seq=inboxMatch[1],trigger=ib.querySelector('button[data-inbox-history-seq=\"'+seq+'\"]');"
    "openInboxHistory(seq,trigger,{readOnly:!trigger});"
    "return;"
    "}"
    "if(!/^#case-\\d+$/.test(hash))return;"
    "var row=document.getElementById(hash.slice(1));"
    "if(!row||row.closest('.view-swap-loading')||(histDlg&&histDlg.open))return;"
    "var trigger=row.querySelector('.case-history-trigger');"
    "if(trigger)trigger.click();"
    "}"
    "if(document.addEventListener)document.addEventListener('click',onCaseClick);"
    "function onGridClick(e){"
    "var tog=e.target&&e.target.closest?e.target.closest('.panel--queue-main .case-filter-toggle a[href]'):null;"
    "if(tog){"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "try{"
    "var tu=new URL(tog.href,location.href);"
    "var showAll=tu.searchParams.get('show')==='all';"
    "var curShow=curSp().get('show')==='all';"
    "if(showAll===curShow&&(!q||!q.classList.contains('is-loading')))return;"
    "loadLists({pageSize:curSize(),explicitSize:false,onlyQueue:true,showClosed:showAll});"
    "}catch(err){location.assign(tog.href);}"
    "return;"
    "}"
    "var a=e.target&&e.target.closest?e.target.closest('.panel--queue-main .inbox-paging a[href],#urgent-banners .inbox-paging a[href]'):null;"
    "if(!a)return;"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "try{"
    "var u=new URL(a.href,location.href);"
    "var sz=u.searchParams.get('page_size')||curSize();"
    "loadLists({pageSize:sz,explicitSize:false,onlyQueue:true,queuePages:u.searchParams});"
    "}catch(err){location.assign(a.href);}"
    "}"
    "var histDlg=null,histMeta=null,histBody=null,histReply=null,histFootNote=null,histTrigger=null,histReqId=0,histCtrl=null,histSeq=0,histReplying=false,histBatchSeqs='',histBatchSeq='';"
    "function mkEl(tag,cls,txt){"
    "var el=document.createElement(tag);"
    "if(cls)el.className=cls;"
    "if(txt!==undefined&&txt!==null)el.textContent=String(txt);"
    "return el;"
    "}"
    "function closeHistory(){"
    "histReqId+=1;"
    "if(histCtrl){try{histCtrl.abort();}catch(err){}histCtrl=null;}"
    "if(!histDlg)return;"
    "if(typeof histDlg.close==='function'&&histDlg.open){histDlg.close();}else{histDlg.removeAttribute('open');}"
    "}"
    "function ensureHistoryDialog(){"
    "if(histDlg)return histDlg;"
    "if(!document.createElement||!document.body)return null;"
    "var existing=document.getElementById('inbox-history-dialog');"
    "if(existing){"
    "histDlg=existing;"
    "histMeta=existing.querySelector('.inbox-history-meta');"
    "histBody=existing.querySelector('.inbox-history-body');"
    "histReply=existing.querySelector('.inbox-history-reply');"
    "histFootNote=existing.querySelector('.inbox-history-foot-note');"
    "return histDlg;"
    "}"
    "var dlg=mkEl('dialog','inbox-history-dialog');"
    "dlg.id='inbox-history-dialog';"
    "dlg.setAttribute('aria-labelledby','inbox-history-title');"
    "var shell=mkEl('div','inbox-history-shell');"
    "var head=mkEl('div','inbox-history-head');"
    "var hMain=mkEl('div','inbox-history-head-main');"
    "var title=mkEl('h3','inbox-history-title','对话历史记录');"
    "title.id='inbox-history-title';"
    "var meta=mkEl('div','inbox-history-meta');"
    "hMain.appendChild(title);hMain.appendChild(meta);"
    "var closeX=mkEl('button','inbox-history-close','×');"
    "closeX.type='button';closeX.setAttribute('aria-label','关闭历史记录');"
    "closeX.addEventListener('click',closeHistory);"
    "head.appendChild(hMain);head.appendChild(closeX);"
    "var body=mkEl('div','inbox-history-body');"
    "var replyBox=mkEl('div','inbox-history-reply');"
    "replyBox.hidden=true;"
    "var foot=mkEl('div','inbox-history-foot');"
    "var fNote=mkEl('span','inbox-history-foot-note');"
    "var fBtn=mkEl('button','button button--quiet button--xs','关闭');"
    "fBtn.type='button';"
    "fBtn.addEventListener('click',closeHistory);"
    "foot.appendChild(fNote);foot.appendChild(fBtn);"
    "shell.appendChild(head);shell.appendChild(body);shell.appendChild(replyBox);shell.appendChild(foot);"
    "dlg.appendChild(shell);"
    "dlg.addEventListener('click',function(ev){if(ev.target===dlg)closeHistory();});"
    "dlg.addEventListener('close',function(){"
    "histReqId+=1;"
    "if(histCtrl){try{histCtrl.abort();}catch(err){}histCtrl=null;}"
    "if(histTrigger&&typeof histTrigger.focus==='function'&&(!document.contains||document.contains(histTrigger))){"
    "try{histTrigger.focus();}catch(err){}"
    "}"
    "});"
    "document.body.appendChild(dlg);"
    "histDlg=dlg;histMeta=meta;histBody=body;histReply=replyBox;histFootNote=fNote;"
    "return histDlg;"
    "}"
    "function clearNode(node){if(!node)return;while(node.firstChild)node.removeChild(node.firstChild);}"
    "function safeTone(t){return t==='good'||t==='ochre'||t==='urgent'||t==='muted'||t==='special'?t:'muted';}"
    "function appendHiddenField(fm,name,val){"
    "var inp=document.createElement('input');"
    "inp.type='hidden';inp.name=name;inp.value=String(val);"
    "inp.setAttribute('type','hidden');inp.setAttribute('name',name);inp.setAttribute('value',String(val));"
    "fm.appendChild(inp);"
    "}"
    "function collectReplyStateParams(){"
    "var sp=curSp();"
    "var res=[['view',sp.get('view')||'all'],['show',sp.get('show')==='all'?'all':'open'],['inbox_filter',curFilter()]];"
    "var sz=curSize();if(sz&&sz!=='50')res.push(['page_size',sz]);"
    "queuePageKeys.forEach(function(k){var page=sp.get(k);if(page&&page!=='1')res.push([k,page]);});"
    "var ip=curPage();if(ip&&ip!=='1')res.push(['inbox_page',ip]);"
    "return res;"
    "}"
    "function setReplyStatus(el,kind,text){"
    "if(!el)return;"
    "el.textContent=text||'';"
    "el.className='inbox-history-reply-status'+(kind==='error'?' is-error':(kind==='ok'?' is-ok':''));"
    "el.setAttribute('role',kind==='error'?'alert':'status');"
    "}"
    "var lbDlg=null,lbImg=null,lbTrigger=null;"
    "var ALLOWED_REPLY_IMG_TYPES={'image/png':1,'image/jpeg':1,'image/gif':1};"
    "var MAX_REPLY_IMG_BYTES=10*1024*1024;"
    "function isSafeMediaUrl(u){"
    "var s=String(u||'').trim();"
    "return s.indexOf('/dashboard/media/')===0&&s.indexOf('..')===-1;"
    "}"
    "function isSafeHttpUrl(u){"
    "var s=String(u||'').trim();"
    "return /^https?:\\/\\/[^\\s<>\"']+$/i.test(s);"
    "}"
    "function closeLightbox(){"
    "if(!lbDlg)return;"
    "if(typeof lbDlg.close==='function'&&lbDlg.open){lbDlg.close();}else{lbDlg.removeAttribute('open');}"
    "}"
    "function ensureLightboxDialog(){"
    "if(lbDlg)return lbDlg;"
    "if(!document.createElement||!document.body)return null;"
    "var existing=document.getElementById('media-lightbox-dialog');"
    "if(existing){"
    "lbDlg=existing;"
    "lbImg=existing.querySelector('.media-lightbox-img')||existing.querySelector('img');"
    "return lbDlg;"
    "}"
    "var dlg=mkEl('dialog','media-lightbox-dialog');"
    "dlg.id='media-lightbox-dialog';"
    "dlg.setAttribute('aria-label','图片预览');"
    "var shell=mkEl('div','media-lightbox-shell');"
    "var closeBtn=mkEl('button','media-lightbox-close','×');"
    "closeBtn.type='button';closeBtn.setAttribute('type','button');"
    "closeBtn.setAttribute('aria-label','关闭图片预览');"
    "closeBtn.addEventListener('click',closeLightbox);"
    "var img=mkEl('img','media-lightbox-img');"
    "img.alt='图片预览';img.setAttribute('alt','图片预览');"
    "shell.appendChild(closeBtn);shell.appendChild(img);"
    "dlg.appendChild(shell);"
    "dlg.addEventListener('click',function(ev){if(ev&&ev.target===dlg)closeLightbox();});"
    "dlg.addEventListener('close',function(){"
    "if(lbImg){lbImg.removeAttribute('src');lbImg.src='';}"
    "if(lbTrigger&&typeof lbTrigger.focus==='function'&&(!document.contains||document.contains(lbTrigger))){"
    "try{lbTrigger.focus();}catch(err){}"
    "}"
    "lbTrigger=null;"
    "});"
    "document.body.appendChild(dlg);"
    "lbDlg=dlg;lbImg=img;"
    "return lbDlg;"
    "}"
    "function openLightbox(src,triggerEl){"
    "if(!isSafeMediaUrl(src))return;"
    "var dlg=ensureLightboxDialog();"
    "if(!dlg||!lbImg)return;"
    "lbTrigger=triggerEl||null;"
    "lbImg.src=src;lbImg.setAttribute('src',src);"
    "if(typeof dlg.showModal==='function'){if(!dlg.open)dlg.showModal();}else{dlg.setAttribute('open','');}"
    "}"
    "function isValidReplyImageFile(f){"
    "if(!f)return {ok:false,msg:'图片格式不支持，请上传 PNG、JPG 或 GIF 图片。'};"
    "var t=String(f.type||'').toLowerCase();"
    "var nm=String(f.name||'').toLowerCase();"
    "var typeOk=Boolean(ALLOWED_REPLY_IMG_TYPES[t])||(!t&&/\\.(png|jpe?g|gif)$/.test(nm));"
    "if(!typeOk)return {ok:false,msg:'图片格式不支持，请上传 PNG、JPG 或 GIF 图片。'};"
    "if(typeof f.size==='number'&&f.size>MAX_REPLY_IMG_BYTES){"
    "return {ok:false,msg:'图片文件超过 10MB 上限，请压缩后再试。'};"
    "}"
    "return {ok:true,msg:''};"
    "}"
    "function parseRemainingQuota(rep){"
    "if(rep&&typeof rep.remaining_quota==='number'&&isFinite(rep.remaining_quota)){"
    "return Math.max(0,Math.floor(rep.remaining_quota));"
    "}"
    "var b=String((rep&&rep.quota_badge)||'');"
    "var m=b.match(/(\\d+)\\s*\\/\\s*(\\d+)/);"
    "if(m){"
    "var used=parseInt(m[1],10),lim=parseInt(m[2],10);"
    "if(isFinite(used)&&isFinite(lim))return Math.max(0,lim-used);"
    "}"
    "return 5;"
    "}"
    "function formRemainingQuota(fm){"
    "if(!fm||typeof fm.getAttribute!=='function')return 5;"
    "var raw=fm.getAttribute('data-remaining-quota');"
    "if(raw!==null&&raw!==''){"
    "var n=parseInt(raw,10);"
    "if(isFinite(n))return Math.max(0,n);"
    "}"
    "return 5;"
    "}"
    "var MAX_REPLY_IMAGES=5;"
    "function loadFileThumb(fileObj,imgEl){"
    "if(!fileObj||!imgEl||typeof window.FileReader!=='function')return;"
    "try{"
    "var reader=new window.FileReader();"
    "reader.onload=function(){"
    "var res=String(reader.result||'');"
    "if(res.indexOf('data:image/')===0){imgEl.src=res;imgEl.setAttribute('src',res);}"
    "};"
    "reader.readAsDataURL(fileObj);"
    "}catch(err){}"
    "}"
    "function formatReplyFileSize(fileObj){"
    "return typeof fileObj.size==='number'?Math.max(1,Math.round(fileObj.size/1024))+' KB':'';"
    "}"
    "function formatReplyFileLabel(fileObj){"
    "var szKb=formatReplyFileSize(fileObj);"
    "return (fileObj.name||'粘贴的图片')+(szKb?' ('+szKb+')':'');"
    "}"
    "function renderImagePreview(filesArg,previewWrap,previewImg,previewName){"
    "if(!previewWrap)return;"
    "var list=Array.isArray(filesArg)?filesArg:(filesArg?[filesArg]:[]);"
    "var listBox=typeof previewWrap.querySelector==='function'?previewWrap.querySelector('.reply-media-list'):null;"
    "var clearAllBtn=typeof previewWrap.querySelector==='function'?previewWrap.querySelector('.reply-media-clear'):null;"
    "if(!list.length){"
    "previewWrap.hidden=true;"
    "if(listBox)clearNode(listBox);"
    "if(previewImg){previewImg.removeAttribute('src');previewImg.src='';}"
    "if(previewName)previewName.textContent='';"
    "return;"
    "}"
    "previewWrap.hidden=false;"
    "if(listBox){"
    "clearNode(listBox);"
    "list.forEach(function(fileObj,idx){"
    "var chip=mkEl('span','reply-media-chip');"
    "var img=mkEl('img','reply-media-preview-img');"
    "img.alt='待发送图片预览';img.setAttribute('alt','待发送图片预览');"
    "var meta=mkEl('span','reply-media-chip-meta');"
    "var rawName=fileObj.name||'粘贴的图片';"
    "var nm=mkEl('span','reply-media-preview-name',rawName);"
    "nm.setAttribute('title',rawName);"
    "meta.appendChild(nm);"
    "var sz=formatReplyFileSize(fileObj);"
    "if(sz){meta.appendChild(mkEl('span','reply-media-preview-size',sz));}"
    "var rm=mkEl('button','reply-media-chip-remove','×');"
    "rm.type='button';rm.setAttribute('type','button');"
    "rm.setAttribute('data-remove-idx',String(idx));"
    "rm.setAttribute('aria-label','移除图片');"
    "chip.appendChild(img);chip.appendChild(meta);chip.appendChild(rm);"
    "listBox.appendChild(chip);"
    "loadFileThumb(fileObj,img);"
    "});"
    "if(clearAllBtn){clearAllBtn.hidden=(list.length<2);}"
    "return;"
    "}"
    "var first=list[0];"
    "if(previewName){previewName.textContent=formatReplyFileLabel(first)+(list.length>1?' 等 '+list.length+' 张':'');}"
    "if(previewImg)loadFileThumb(first,previewImg);"
    "}"
    "function extractPastedImages(ev){"
    "var cd=ev&&(ev.clipboardData||(ev.originalEvent&&ev.originalEvent.clipboardData));"
    "if(!cd)return [];"
    "var out=[];"
    "var items=cd.items;"
    "if(items&&items.length){"
    "for(var i=0;i<items.length;i++){"
    "var it=items[i];"
    "if(it&&it.kind==='file'&&ALLOWED_REPLY_IMG_TYPES[String(it.type||'').toLowerCase()]&&typeof it.getAsFile==='function'){var pf=it.getAsFile();if(pf)out.push(pf);}"
    "}"
    "}"
    "if(out.length)return out;"
    "var files=cd.files;"
    "if(files&&files.length){"
    "for(var j=0;j<files.length;j++){"
    "if(files[j]&&ALLOWED_REPLY_IMG_TYPES[String(files[j].type||'').toLowerCase()])out.push(files[j]);"
    "}"
    "}"
    "return out;"
    "}"
    "function syncFilesToInput(fi,fileList){"
    "if(!fi)return;"
    "if(!fileList.length){try{fi.value='';}catch(err){}return;}"
    "if(typeof window.DataTransfer==='function'){"
    "try{"
    "var dt=new window.DataTransfer();"
    "fileList.forEach(function(f){dt.items.add(f);});"
    "fi.files=dt.files;"
    "}catch(err){}"
    "}"
    "}"
    "function appendValidatedImages(existing,incoming){"
    "var next=Array.isArray(existing)?existing.slice():[];"
    "var errMsg='';"
    "for(var i=0;i<incoming.length;i++){"
    "var f=incoming[i];"
    "if(!f)continue;"
    "var chk=isValidReplyImageFile(f);"
    "if(!chk.ok){errMsg=chk.msg;continue;}"
    "if(next.length>=MAX_REPLY_IMAGES){errMsg='单次最多同时发送 '+MAX_REPLY_IMAGES+' 张图片。';break;}"
    "next.push(f);"
    "}"
    "return {files:next,errMsg:errMsg};"
    "}"
    "function updateReplyQuotaState(fm,ta,filesArg,costEl,sendBtn,remainingQuota){"
    "var hasText=Boolean(String((ta&&ta.value)||'').trim());"
    "var imgCount=Array.isArray(filesArg)?filesArg.length:(filesArg?1:0);"
    "var totalCost=(hasText?1:0)+imgCount;"
    "var rem=(typeof remainingQuota==='number'&&isFinite(remainingQuota))?Math.max(0,Math.floor(remainingQuota)):5;"
    "if(totalCost>=2){"
    "if(costEl){"
    "costEl.hidden=false;"
    "if(rem>=totalCost){"
    "costEl.className='reply-quota-cost is-dual';"
    "costEl.textContent='本次将消耗 '+totalCost+' 条额度';"
    "}else{"
    "costEl.className='reply-quota-cost is-blocked';"
    "costEl.textContent='本次将消耗 '+totalCost+' 条额度（当前仅剩 '+rem+' 条，请减少图片或分开发送）';"
    "}"
    "}"
    "if(sendBtn)sendBtn.disabled=(rem<totalCost);"
    "return rem>=totalCost;"
    "}"
    "if(costEl){"
    "costEl.hidden=true;"
    "costEl.className='reply-quota-cost';"
    "costEl.textContent='';"
    "}"
    "if(sendBtn)sendBtn.disabled=false;"
    "return true;"
    "}"
    "function getInlineFiles(fm,fi){"
    "if(fm&&Array.isArray(fm._replyImages))return fm._replyImages;"
    "var raw=(fi&&fi.files)?Array.prototype.slice.call(fi.files):[];"
    "return raw;"
    "}"
    "function syncInlineReplyForm(fm,warnMsg){"
    "if(!fm||typeof fm.querySelector!=='function')return true;"
    "var ta=fm.querySelector('textarea[name=\"reply_text\"]');"
    "var fi=fm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||fm.querySelector('input[type=\"file\"]');"
    "var costEl=fm.querySelector('.reply-quota-cost');"
    "var sendBtn=fm.querySelector('button[type=\"submit\"]');"
    "var prevWrap=fm.querySelector('.reply-media-preview');"
    "var prevImg=prevWrap&&(prevWrap.querySelector('.reply-media-preview-img')||prevWrap.querySelector('img'));"
    "var prevName=prevWrap&&(prevWrap.querySelector('.reply-media-preview-name')||prevWrap.querySelector('.reply-media-name'));"
    "var files=getInlineFiles(fm,fi);"
    "renderImagePreview(files,prevWrap,prevImg,prevName);"
    "var okQuota=updateReplyQuotaState(fm,ta,files,costEl,sendBtn,formRemainingQuota(fm));"
    "if(warnMsg&&costEl&&okQuota){costEl.hidden=false;costEl.className='reply-quota-cost is-blocked';costEl.textContent=warnMsg;}"
    "return okQuota;"
    "}"
    "function submitHistoryReply(fm,ta,getFiles,sendBtn,statusEl,seqNum,remainingQuota,resetFiles,onStateChange){"
    "if(histReplying)return;"
    "var text=String((ta&&ta.value)||'').trim();"
    "var rawFiles=typeof getFiles==='function'?getFiles():[];"
    "var files=Array.isArray(rawFiles)?rawFiles:(rawFiles?[rawFiles]:[]);"
    "if(!text&&!files.length){"
    "var emptyMsg='请输入回复文字或选择要发送的图片。';"
    "setReplyStatus(statusEl,'error',emptyMsg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('无法发送回复',emptyMsg);"
    "if(ta&&typeof ta.focus==='function'){try{ta.focus();}catch(err){}}"
    "return;"
    "}"
    "var totalCost=(text?1:0)+files.length;"
    "if(totalCost>remainingQuota){"
    "var qMsg='本次回复需要消耗 '+totalCost+' 条回复额度，当前仅剩 '+remainingQuota+' 条。';"
    "setReplyStatus(statusEl,'error',qMsg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('回复额度不足',qMsg);"
    "return;"
    "}"
    "histReplying=true;"
    "if(sendBtn){sendBtn.disabled=true;sendBtn.textContent='发送中…';}"
    "setReplyStatus(statusEl,'','');"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showLoading('正在发送微信回复','正在通过微信客服接口向读者发送回复内容（含图片上传），请稍候…');"
    "var pairs=collectReplyStateParams();"
    "['batch_seqs','reader_event_snapshot'].forEach(function(name){"
    "var field=fm.querySelector('input[name=\"'+name+'\"]');"
    "if(field&&field.value)pairs.push([name,field.value]);});"
    "var actionUrl=(fm&&fm.getAttribute('action'))||('/dashboard/librarian/inbox/'+encodeURIComponent(String(seqNum))+'/reply');"
    "var fetchHeaders={'Accept':'application/json','X-Requested-With':'fetch'};"
    "var reqBody;"
    "if(files.length&&typeof window.FormData==='function'){"
    "var fd=new window.FormData();"
    "pairs.forEach(function(kv){fd.append(kv[0],kv[1]);});"
    "if(text)fd.append('reply_text',text);"
    "files.forEach(function(f,idx){fd.append('reply_image',f,f.name||('reply-'+(idx+1)+'.png'));});"
    "reqBody=fd;"
    "}else{"
    "pairs.push(['reply_text',text]);"
    "fetchHeaders['Content-Type']='application/x-www-form-urlencoded;charset=UTF-8';"
    "reqBody=pairs.map(function(kv){return encodeURIComponent(kv[0])+'='+encodeURIComponent(kv[1]);}).join('&');"
    "}"
    "fetch(actionUrl,{"
    "method:'POST',"
    "credentials:'same-origin',"
    "cache:'no-store',"
    "headers:fetchHeaders,"
    "body:reqBody"
    "}).then(function(res){"
    "if(res.status===401||res.status===403){return {ok:false,message:'登录状态已过期或无回复权限，请刷新页面后重试。'};}"
    "return res.json().then(function(d){"
    "if(!d||typeof d.ok!=='boolean'||(d.ok&&!res.ok))throw new Error('invalid reply receipt');"
    "return d;"
    "});"
    "}).then(function(out){"
    "histReplying=false;"
    "if(seqNum!==histSeq){if(window.__dashboardFeedback)window.__dashboardFeedback.close(true);return;}"
    "if(out&&out.ok){"
    "cache=Object.create(null);"
    "if(ta)ta.value='';"
    "if(typeof resetFiles==='function')resetFiles();"
    "var okMsg=out.message||'微信回复已发送。';"
    "var stillOpen=!!(histDlg&&(histDlg.open||(typeof histDlg.hasAttribute==='function'&&histDlg.hasAttribute('open'))));"
    "if(stillOpen){openInboxHistory(seqNum,histTrigger,{keepOpen:true,scrollToBottom:true,caseId:histCaseId,feedback:{kind:'ok',text:okMsg}});}"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showSuccess('微信回复已发送',okMsg);"
    "if(typeof autoRefresh==='function')autoRefresh();"
    "return;"
    "}"
    "if(out&&out.result==='partial-sent'){"
    "cache=Object.create(null);"
    "if(ta)ta.value='';"
    "if(typeof resetFiles==='function')resetFiles();"
    "var partMsg=out.message||'部分回复已发出，其余图片发送失败。';"
    "var openPartial=!!(histDlg&&(histDlg.open||(typeof histDlg.hasAttribute==='function'&&histDlg.hasAttribute('open'))));"
    "if(openPartial){openInboxHistory(seqNum,histTrigger,{keepOpen:true,scrollToBottom:true,caseId:histCaseId,feedback:{kind:'error',text:partMsg}});}"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('部分图片发送失败',partMsg);"
    "if(typeof autoRefresh==='function')autoRefresh();"
    "return;"
    "}"
    "if(sendBtn){sendBtn.disabled=false;sendBtn.textContent='发送微信回复';}"
    "if(typeof onStateChange==='function')onStateChange();"
    "var failMsg=(out&&out.message)||'发送失败，请稍后重试。';"
    "setReplyStatus(statusEl,'error',failMsg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError(out.result==='send-unknown'?'微信回复结果未确认':'微信回复发送失败',failMsg);"
    "}).catch(function(){"
    "histReplying=false;"
    "if(seqNum!==histSeq){if(window.__dashboardFeedback)window.__dashboardFeedback.close(true);return;}"
    "if(sendBtn){sendBtn.disabled=false;sendBtn.textContent='发送微信回复';}"
    "if(typeof onStateChange==='function')onStateChange();"
    "var netMsg='未收到发送回执，请先核对微信记录，避免重复发送。';"
    "setReplyStatus(statusEl,'error',netMsg);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('微信回复结果未确认',netMsg);"
    "});"
    "}"
    "function addTemplatePicker(fm,ta,onInput){"
    "var tpl=document.getElementById('reply-templates');"
    "if(!tpl||fm.querySelector('.inbox-template-bar'))return;"
    "var bar=tpl.content.firstElementChild.cloneNode(true);"
    "var select=bar.querySelector('select');"
    "var fill=bar.querySelector('button');"
    "select.addEventListener('change',function(){fill.disabled=!select.value;});"
    "fill.addEventListener('click',function(){"
    "ta.value=select.value;onInput();ta.focus();"
    "});"
    "fm.insertBefore(bar,fm.firstChild);"
    "}"
    "function renderHistoryReply(data,opts){"
    "var feedback=opts&&opts.feedback;"
    "if(!histReply)return;"
    "clearNode(histReply);"
    "var rep=(data&&data.reply&&typeof data.reply==='object')?data.reply:null;"
    "if(!rep||!rep.permitted){histReply.hidden=true;return;}"
    "histReply.hidden=false;"
    "var rHead=mkEl('div','inbox-history-reply-head');"
    "var rMeta=mkEl('div','inbox-history-reply-meta');"
    "rMeta.appendChild(mkEl('span','inbox-history-reply-label','直接回复读者'));"
    "if(rep.quota_badge){rMeta.appendChild(mkEl('span','badge '+safeTone(rep.quota_tone),rep.quota_badge));}"
    "rHead.appendChild(rMeta);"
    "if(rep.can_reply&&rep.can_draft_preset){"
    "rHead.appendChild(mkEl('span','inbox-history-reply-hint','自动检测可整理为常用模板'));"
    "}"
    "histReply.appendChild(rHead);"
    "if(rep.can_reply&&rep.action){"
    "var seqNum=parseInt(String((data&&data.seq)||histSeq||'0'),10)||histSeq;"
    "var remainingQuota=parseRemainingQuota(rep);"
    "var selectedFiles=[];"
    "var fm=mkEl('form','inbox-history-reply-form');"
    "var action=opts.caseId?'/dashboard/librarian/cases/'+opts.caseId+'/reply':(histBatchSeq?'/dashboard/librarian/inbox/'+encodeURIComponent(histBatchSeq)+'/reply':rep.action);"
    "fm.method='post';fm.setAttribute('method','post');fm.setAttribute('action',action);"
    "fm.setAttribute('enctype','multipart/form-data');"
    "fm.setAttribute('data-remaining-quota',String(remainingQuota));"
    "collectReplyStateParams().forEach(function(kv){appendHiddenField(fm,kv[0],kv[1]);});"
    "if(histBatchSeqs&&!opts.caseId)appendHiddenField(fm,'batch_seqs',histBatchSeqs);"
    "if(rep.reader_event_snapshot)appendHiddenField(fm,'reader_event_snapshot',rep.reader_event_snapshot);"
    "var composer=mkEl('div','reply-composer');"
    "var ta=mkEl('textarea','form-control reply-textarea inbox-history-reply-textarea');"
    "ta.name='reply_text';ta.maxLength=600;ta.required=false;"
    "ta.placeholder='输入要直接发送给读者的微信回复（最多 600 字），也可直接粘贴截图';"
    "ta.setAttribute('name','reply_text');ta.setAttribute('rows','4');ta.setAttribute('maxlength','600');"
    "ta.setAttribute('aria-label','回复读者消息');"
    "ta.setAttribute('placeholder','输入要直接发送给读者的微信回复（最多 600 字），也可直接粘贴截图');"
    "var prevWrap=mkEl('div','reply-media-preview');"
    "prevWrap.hidden=true;"
    "var prevList=mkEl('span','reply-media-list');"
    "var clearBtn=mkEl('button','reply-media-clear','清空');"
    "clearBtn.type='button';clearBtn.setAttribute('type','button');clearBtn.setAttribute('aria-label','清空全部图片');"
    "clearBtn.hidden=true;"
    "prevWrap.appendChild(prevList);prevWrap.appendChild(clearBtn);"
    "var mediaBar=mkEl('div','reply-media-bar reply-composer-toolbar');"
    "var toolsBox=mkEl('div','reply-composer-tools');"
    "var pickerLbl=mkEl('label','reply-media-pick');"
    "pickerLbl.setAttribute('title','支持多选 PNG / JPG / GIF（单张 10MB 以内，最多 5 张），也可直接粘贴截图');"
    "if(typeof document.createElementNS==='function'){"
    "var svgNs='http://www.w3.org/2000/svg';"
    "var ic=document.createElementNS(svgNs,'svg');"
    "ic.setAttribute('class','reply-media-pick-icon');ic.setAttribute('viewBox','0 0 16 16');"
    "ic.setAttribute('width','15');ic.setAttribute('height','15');ic.setAttribute('fill','none');"
    "ic.setAttribute('stroke','currentColor');ic.setAttribute('stroke-width','1.4');"
    "ic.setAttribute('stroke-linecap','round');ic.setAttribute('stroke-linejoin','round');"
    "ic.setAttribute('aria-hidden','true');"
    "var r1=document.createElementNS(svgNs,'rect');r1.setAttribute('x','2');r1.setAttribute('y','2.5');r1.setAttribute('width','12');r1.setAttribute('height','11');r1.setAttribute('rx','1.8');"
    "var c1=document.createElementNS(svgNs,'circle');c1.setAttribute('cx','5.8');c1.setAttribute('cy','6.2');c1.setAttribute('r','1.1');"
    "var p1=document.createElementNS(svgNs,'path');p1.setAttribute('d','M2.5 11.5l3.2-3.2a.8.8 0 0 1 1.1 0l1.9 1.9 1.6-1.6a.8.8 0 0 1 1.1 0l2.1 2.1');"
    "ic.appendChild(r1);ic.appendChild(c1);ic.appendChild(p1);pickerLbl.appendChild(ic);"
    "}"
    "pickerLbl.appendChild(mkEl('span','','附图片'));"
    "var fileInput=mkEl('input','reply-image-input');"
    "fileInput.type='file';fileInput.name='reply_image';fileInput.accept='image/png,image/jpeg,image/gif';fileInput.multiple=true;fileInput.hidden=true;"
    "fileInput.setAttribute('type','file');fileInput.setAttribute('name','reply_image');fileInput.setAttribute('accept','image/png,image/jpeg,image/gif');fileInput.setAttribute('multiple','');fileInput.setAttribute('hidden','');"
    "pickerLbl.appendChild(fileInput);"
    "var hintEl=mkEl('span','reply-media-hint','粘贴截图 · 最多 5 张');"
    "var costEl=mkEl('span','reply-quota-cost');"
    "costEl.hidden=true;costEl.setAttribute('aria-live','polite');"
    "toolsBox.appendChild(pickerLbl);toolsBox.appendChild(hintEl);toolsBox.appendChild(costEl);"
    "var submitBox=mkEl('div','reply-composer-submit');"
    "var sendBtn=mkEl('button','button button--xs','发送微信回复');"
    "sendBtn.type='submit';sendBtn.setAttribute('type','submit');"
    "submitBox.appendChild(sendBtn);"
    "mediaBar.appendChild(toolsBox);mediaBar.appendChild(submitBox);"
    "composer.appendChild(ta);composer.appendChild(prevWrap);composer.appendChild(mediaBar);"
    "var statusEl=mkEl('span','inbox-history-reply-status');"
    "statusEl.setAttribute('role','status');"
    "if(feedback&&feedback.text){setReplyStatus(statusEl,feedback.kind||'ok',feedback.text);}"
    "fm.appendChild(composer);fm.appendChild(statusEl);"
    "function syncQuota(){"
    "updateReplyQuotaState(fm,ta,selectedFiles,costEl,sendBtn,remainingQuota);"
    "}"
    "function addSelectedFiles(incoming){"
    "var res=appendValidatedImages(selectedFiles,incoming);"
    "selectedFiles=res.files;"
    "try{fileInput.value='';}catch(err){}"
    "if(res.errMsg){setReplyStatus(statusEl,'error',res.errMsg);if(window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',res.errMsg);}else{setReplyStatus(statusEl,'','');}"
    "renderImagePreview(selectedFiles,prevWrap,null,null);"
    "syncQuota();"
    "}"
    "function clearSelectedFiles(){"
    "selectedFiles=[];"
    "try{fileInput.value='';}catch(err){}"
    "renderImagePreview(selectedFiles,prevWrap,null,null);"
    "syncQuota();"
    "}"
    "fileInput.addEventListener('change',function(){"
    "var picked=fileInput.files?Array.prototype.slice.call(fileInput.files):[];"
    "if(picked.length)addSelectedFiles(picked);"
    "});"
    "prevWrap.addEventListener('click',function(ev){"
    "var rm=ev&&ev.target&&ev.target.closest?ev.target.closest('.reply-media-chip-remove'):null;"
    "if(!rm)return;"
    "var idx=parseInt(rm.getAttribute('data-remove-idx')||'-1',10);"
    "if(isFinite(idx)&&idx>=0&&idx<selectedFiles.length){"
    "selectedFiles.splice(idx,1);"
    "renderImagePreview(selectedFiles,prevWrap,null,null);"
    "syncQuota();"
    "}"
    "});"
    "clearBtn.addEventListener('click',clearSelectedFiles);"
    "ta.addEventListener('input',syncQuota);"
    "ta.addEventListener('paste',function(ev){"
    "var pasted=extractPastedImages(ev);"
    "if(pasted.length){if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();addSelectedFiles(pasted);}"
    "});"
    "ta.addEventListener('keydown',function(ev){"
    "if(ev&&(ev.ctrlKey||ev.metaKey)&&ev.key==='Enter'){ev.preventDefault();submitHistoryReply(fm,ta,function(){return selectedFiles;},sendBtn,statusEl,seqNum,remainingQuota,clearSelectedFiles,syncQuota);}"
    "});"
    "fm.addEventListener('submit',function(ev){"
    "if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();"
    "submitHistoryReply(fm,ta,function(){return selectedFiles;},sendBtn,statusEl,seqNum,remainingQuota,clearSelectedFiles,syncQuota);"
    "});"
    "addTemplatePicker(fm,ta,syncQuota);"
    "histReply.appendChild(fm);"
    "if(opts.draft){ta.value=opts.draft;syncQuota();}"
    "if(opts.focusReply)ta.focus();"
    "}else{"
    "if(feedback&&feedback.text){"
    "var fbEl=mkEl('p','inbox-history-reply-status');"
    "setReplyStatus(fbEl,feedback.kind||'ok',feedback.text);"
    "histReply.appendChild(fbEl);"
    "}"
    "histReply.appendChild(mkEl('p','panel-note inbox-history-reply-blocked',rep.blocked_note||'已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。'));"
    "}"
    "}"
    "function renderHistoryActions(it,reply){"
    "var meta=it.inbox_action;"
    "if(it.role!=='reader'||!it.seq||!meta||!meta.can_feedback)return null;"
    "var wrap=mkEl('div','inbox-remediation-actions inbox-history-actions');"
    "var details=mkEl('details','inbox-action-details');"
    "details.appendChild(mkEl('summary','button button--quiet button--xs','转入反馈'));"
    "var fm=mkEl('form','inbox-operation-form');"
    "fm.method='post';fm.setAttribute('method','post');"
    "fm.setAttribute('action','/dashboard/librarian/inbox/'+encodeURIComponent(String(it.seq))+'/to-feedback');"
    "fm.addEventListener('submit',function(ev){"
    "var text=histReply.querySelector('textarea'),preview=histReply.querySelector('.reply-media-preview');"
    "if(((text&&text.value.trim())||(preview&&!preview.hidden))&&!window.confirm('转入反馈会丢弃未发送的回复文字和图片。继续吗？'))ev.preventDefault();"
    "});"
    "collectReplyStateParams().forEach(function(kv){appendHiddenField(fm,kv[0],kv[1]);});"
    "fm.appendChild(mkEl('p','panel-note','仅将此条私信收录到「意见反馈」。'));"
    "if(reply&&reply.can_reply){"
    "var receipt=mkEl('label','inbox-receipt-check');"
    "var cb=mkEl('input');cb.type='checkbox';cb.name='send_receipt';cb.value='yes';"
    "cb.setAttribute('type','checkbox');cb.setAttribute('name','send_receipt');cb.setAttribute('value','yes');"
    "receipt.appendChild(cb);receipt.appendChild(document.createTextNode(' 同时补发反馈回执'));fm.appendChild(receipt);"
    "}"
    "var submit=mkEl('button','button button--xs','确认转入反馈');"
    "submit.type='submit';submit.setAttribute('type','submit');fm.appendChild(submit);"
    "details.appendChild(fm);wrap.appendChild(details);"
    "return wrap;"
    "}"
    "function historyItem(it,reply){"
    "var role=it.role==='auto'?'auto':(it.role==='staff'?'staff':'reader');"
    "var st=it.status==='failed'||it.status==='note'||it.status==='sent'?it.status:'';"
    "var cls='inbox-history-item inbox-history-item--'+role;"
    "if(st)cls+=' inbox-history-item--'+st;"
    "if(it.is_current)cls+=' is-current';"
    "var li=mkEl('li',cls);"
    "var iHead=mkEl('div','inbox-history-item-head');"
    "var who=mkEl('div','inbox-history-item-who');"
    "who.appendChild(mkEl('strong','inbox-history-role',it.role_label||'读者'));"
    "if(it.sub_label){who.appendChild(mkEl('span','badge '+safeTone(it.badge_tone),it.sub_label));}"
    "if(it.is_current)who.appendChild(mkEl('span','badge inbox-history-current-badge','当前消息'));"
    "var tm=mkEl('time','inbox-history-time',it.time_short||'');"
    "if(it.time_full)tm.setAttribute('title',it.time_full);"
    "iHead.appendChild(who);iHead.appendChild(tm);"
    "li.appendChild(iHead);"
    "var lm=(it.link_meta&&typeof it.link_meta==='object')?it.link_meta:null;"
    "var att=(it.attachment&&typeof it.attachment==='object')?it.attachment:null;"
    "if(it.content||(!lm&&!att)){"
    "li.appendChild(mkEl('p','inbox-history-item-body',it.content||''));"
    "}"
    "if(lm&&(lm.url||lm.title||lm.description)){"
    "var safeHref=isSafeHttpUrl(lm.url)?String(lm.url).trim():'';"
    "var card=mkEl(safeHref?'a':'div','msg-link-card');"
    "if(safeHref){"
    "card.href=safeHref;card.setAttribute('href',safeHref);"
    "card.setAttribute('target','_blank');card.setAttribute('rel','noopener noreferrer');"
    "}"
    "var cardTop=mkEl('div','msg-link-head');"
    "cardTop.appendChild(mkEl('span','msg-link-badge','链接'));"
    "cardTop.appendChild(mkEl('span','msg-link-title',lm.title||safeHref||'链接消息'));"
    "card.appendChild(cardTop);"
    "if(lm.description&&lm.description!==lm.title){card.appendChild(mkEl('p','msg-link-desc',lm.description));}"
    "if(safeHref){card.appendChild(mkEl('span','msg-link-url',safeHref));}"
    "li.appendChild(card);"
    "}"
    "if(att){"
    "var mWrap=mkEl('div','msg-media-wrap');"
    "var attUrl=String(att.url||'');"
    "if(att.fetch_status==='ready'&&isSafeMediaUrl(attUrl)){"
    "var tBtn=mkEl('button','media-thumb-btn');"
    "tBtn.type='button';tBtn.setAttribute('type','button');"
    "tBtn.setAttribute('data-media-full',attUrl);tBtn.setAttribute('aria-label','查看大图');"
    "var tImg=mkEl('img','media-thumb-img');"
    "tImg.src=attUrl;tImg.setAttribute('src',attUrl);"
    "tImg.setAttribute('loading','lazy');tImg.setAttribute('alt','图片消息');"
    "tBtn.appendChild(tImg);"
    "if(att.is_gif){tBtn.appendChild(mkEl('span','media-gif-tag','GIF'));}"
    "mWrap.appendChild(tBtn);"
    "}else{"
    "var stTxt=att.fetch_status==='pending'?'图片加载中…':'图片暂不可查看';"
    "mWrap.appendChild(mkEl('span','media-status-pill',stTxt));"
    "}"
    "li.appendChild(mWrap);"
    "}"
    "var operations=reply?renderHistoryActions(it,reply):null;"
    "if(operations)li.appendChild(operations);"
    "return li;"
    "}"
    "function renderHistoryData(data,opts){"
    "opts=opts||{};"
    "clearNode(histMeta);clearNode(histBody);"
    "if(!data||typeof data!=='object'){"
    "histBody.appendChild(mkEl('p','inbox-history-state','暂无历史记录。'));"
    "renderHistoryReply(null,null);"
    "return;"
    "}"
    "if(data.topic_label){"
    "var topicTone=data.is_new_topic?'muted':(data.topic_kind==='staff_case'?'ochre':'good');"
    "histMeta.appendChild(mkEl('span','badge '+topicTone,data.topic_label));"
    "}"
    "if(data.case_badge){"
    "histMeta.appendChild(mkEl('span','badge '+safeTone(data.case_badge.status_tone),data.case_badge.status_label));"
    "}"
    "if(data.summary_text){histMeta.appendChild(mkEl('span','inbox-history-summary',data.summary_text));}"
    "var items=Array.isArray(data.items)?data.items:[];"
    "if(!items.length){"
    "histBody.appendChild(mkEl('p','inbox-history-state','暂无历史记录。'));"
    "}else{"
    "var ol=mkEl('ol','inbox-history-list');"
    "var curNode=null;"
    "items.forEach(function(it){"
    "var li=historyItem(it,opts.readOnly?null:data.reply);"
    "if(it.is_current)curNode=li;"
    "ol.appendChild(li);"
    "});"
    "histBody.appendChild(ol);"
    "if(data.is_new_topic){"
    "histBody.appendChild(mkEl('p','inbox-history-empty-hint','此消息属于新话题，无更早关联历史记录。'));"
    "}"
    "if(opts.scrollToBottom&&typeof histBody.scrollHeight==='number'){"
    "histBody.scrollTop=histBody.scrollHeight;"
    "}else if(curNode&&typeof curNode.scrollIntoView==='function'){"
    "try{curNode.scrollIntoView({block:'nearest'});}catch(err){}"
    "}"
    "}"
    "renderHistoryReply(opts.readOnly?null:data,opts);"
    "if(!opts.readOnly&&ol&&data.reply&&data.reply.can_reply){"
    "watchReaderMessages(histDlg,histReply.querySelector('form'),ol,histBody,histSeq,histCaseId,data);"
    "}"
    "if(histFootNote){"
    "if(opts.readOnly){histFootNote.textContent='此会话不在当前列表中。请从私信列表打开会话后回复。';}"
    "else if(data.case&&data.case.case_id){"
    "histFootNote.textContent='关联工单 #'+data.case.case_id+' · '+(data.case.case_kind_label||'工单')+' · '+(data.case.status_label||'');"
    "}else if(data.topic_kind==='session'){"
    "histFootNote.textContent='按时间顺序展示私信会话';"
    "}else if(data.is_new_topic){"
    "histFootNote.textContent='独立新话题';"
    "}else{"
    "histFootNote.textContent='按时间顺序展示该话题全部历史记录';"
    "}"
    "}"
    "}"
    "if(document.addEventListener){"
    "document.addEventListener('click',function(e){"
    "var mBtn=e&&e.target&&e.target.closest?e.target.closest('[data-media-full]'):null;"
    "if(mBtn){"
    "var mUrl=mBtn.getAttribute('data-media-full')||'';"
    "if(isSafeMediaUrl(mUrl)){"
    "if(typeof e.preventDefault==='function')e.preventDefault();"
    "if(typeof e.stopPropagation==='function')e.stopPropagation();"
    "openLightbox(mUrl,mBtn);"
    "}"
    "return;"
    "}"
    "var rmChip=e&&e.target&&e.target.closest?e.target.closest('form.reply-form .reply-media-chip-remove'):null;"
    "if(rmChip){"
    "var rfm=rmChip.closest('form.reply-form');"
    "var rfi=rfm&&(rfm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||rfm.querySelector('input[type=\"file\"]'));"
    "var rIdx=parseInt(rmChip.getAttribute('data-remove-idx')||'-1',10);"
    "var rList=getInlineFiles(rfm,rfi).slice();"
    "if(isFinite(rIdx)&&rIdx>=0&&rIdx<rList.length){rList.splice(rIdx,1);}"
    "if(rfm)rfm._replyImages=rList;"
    "syncFilesToInput(rfi,rList);"
    "if(rfm)syncInlineReplyForm(rfm);"
    "return;"
    "}"
    "var clrBtn=e&&e.target&&e.target.closest?e.target.closest('form.reply-form .reply-media-clear'):null;"
    "if(clrBtn){"
    "var cfm=clrBtn.closest('form.reply-form');"
    "var cfi=cfm&&(cfm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||cfm.querySelector('input[type=\"file\"]'));"
    "if(cfm)cfm._replyImages=[];"
    "if(cfi){try{cfi.value='';}catch(err){}}"
    "if(cfm)syncInlineReplyForm(cfm);"
    "}"
    "});"
    "document.addEventListener('keydown',function(e){"
    "if(e&&e.key==='Escape'&&lbDlg&&(lbDlg.open||(typeof lbDlg.hasAttribute==='function'&&lbDlg.hasAttribute('open')))){"
    "closeLightbox();"
    "}"
    "});"
    "document.addEventListener('input',function(e){"
    "var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;"
    "if(fm)syncInlineReplyForm(fm);"
    "});"
    "document.addEventListener('change',function(e){"
    "var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;"
    "if(!fm)return;"
    "var fi=fm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||fm.querySelector('input[type=\"file\"]');"
    "if(!fi||e.target!==fi)return;"
    "var picked=fi.files?Array.prototype.slice.call(fi.files):[];"
    "var cur=Array.isArray(fm._replyImages)?fm._replyImages:[];"
    "var merged=appendValidatedImages(cur,picked);"
    "fm._replyImages=merged.files;"
    "syncFilesToInput(fi,merged.files);"
    "syncInlineReplyForm(fm,merged.errMsg);"
    "if(merged.errMsg&&window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',merged.errMsg);"
    "});"
    "document.addEventListener('paste',function(e){"
    "var ta=e&&e.target&&e.target.closest?e.target.closest('form.reply-form textarea[name=\"reply_text\"]'):null;"
    "if(!ta)return;"
    "var pasted=extractPastedImages(e);"
    "if(!pasted.length)return;"
    "var fm=ta.closest('form.reply-form');"
    "var fi=fm&&(fm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||fm.querySelector('input[type=\"file\"]'));"
    "if(!fi)return;"
    "if(typeof e.preventDefault==='function')e.preventDefault();"
    "var cur=getInlineFiles(fm,fi);"
    "var merged=appendValidatedImages(cur,pasted);"
    "fm._replyImages=merged.files;"
    "syncFilesToInput(fi,merged.files);"
    "syncInlineReplyForm(fm,merged.errMsg);"
    "if(merged.errMsg&&window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',merged.errMsg);"
    "});"
    "document.addEventListener('submit',function(e){"
    "var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;"
    "if(!fm)return;"
    "var ta=fm.querySelector('textarea[name=\"reply_text\"]');"
    "var fi=fm.querySelector('input[type=\"file\"][name=\"reply_image\"]')||fm.querySelector('input[type=\"file\"]');"
    "var costEl=fm.querySelector('.reply-quota-cost');"
    "var text=String((ta&&ta.value)||'').trim();"
    "var files=getInlineFiles(fm,fi);"
    "if(!text&&!files.length){"
    "if(typeof e.preventDefault==='function')e.preventDefault();"
    "var emptyMsg='请输入回复文字或选择要发送的图片。';"
    "if(costEl){costEl.hidden=false;costEl.className='reply-quota-cost is-blocked';costEl.textContent=emptyMsg;}"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('无法发送回复',emptyMsg);"
    "if(ta&&typeof ta.focus==='function'){try{ta.focus();}catch(err){}}"
    "return;"
    "}"
    "var totalCost=(text?1:0)+files.length;"
    "var remQ=formRemainingQuota(fm);"
    "if(totalCost>remQ){"
    "if(typeof e.preventDefault==='function')e.preventDefault();"
    "syncInlineReplyForm(fm);"
    "if(window.__dashboardFeedback)window.__dashboardFeedback.showError('回复额度不足','本次将消耗 '+totalCost+' 条额度，当前仅剩 '+remQ+' 条，请减少图片数量或分开发送。');"
    "}"
    "});"
    "}"
    r"""
    function watchReaderMessages(dlg,form,list,body,anchor,caseId,data){
      if(!form)return;
      const snapshot=form.querySelector('input[name="reader_event_snapshot"]');
      if(!snapshot)return;
      const header=dlg.querySelector('.inbox-history-head-main')||dlg.querySelector('.inbox-history-head div');
      const bar=mkEl('div','inbox-history-meta reply-updates');
      const notice=mkEl('span','inbox-history-summary');
      notice.setAttribute('role','status');
      const jump=mkEl('button','button button--quiet button--xs','查看新消息');
      jump.type='button';
      bar.appendChild(notice);bar.appendChild(jump);
      bar.hidden=true;header.appendChild(bar);
      let count=0, timer, stopped=false;
      const pending=new Map();
      const controller=new AbortController();
      function stop(){
        stopped=true;clearTimeout(timer);controller.abort();
        dlg.removeEventListener('close',stop);
        if(dlg.stopReaderWatch===stop)dlg.stopReaderWatch=null;
        bar.remove();
        if(!data){list.remove();snapshot.value='0';}
      }
      dlg.stopReaderWatch=stop;
      dlg.addEventListener('close',stop);
      function status(error){
        const label=count?'收到 '+count+' 条新消息':'';
        const text=[label,error].filter(Boolean).join('。');
        if(notice.textContent!==text)notice.textContent=text;
        bar.hidden=!text;jump.hidden=!count;
      }
      jump.addEventListener('click',()=>list.lastElementChild.scrollIntoView({block:'nearest'}));
      function append(update){
        anchor=update.anchor;
        const atEnd=body.scrollHeight-body.clientHeight-body.scrollTop<32;
        const previous=Number(snapshot.value);
        let latest=previous;
        for(const item of update.items){
          const old=pending.get(item.seq);
          const loading=item.attachment&&item.attachment.fetch_status==='pending';
          if(item.seq<=previous&&(!old||loading))continue;
          item.is_current=false;
          const row=historyItem(item,data&&data.reply);
          if(old){
            const media=old.querySelector('.msg-media-wrap'), replacement=row.querySelector('.msg-media-wrap');
            if(replacement)media.replaceWith(replacement);else media.remove();
            pending.delete(item.seq);
          }else{
            list.appendChild(row);count++;
            latest=Math.max(latest,item.seq);
            if(loading)pending.set(item.seq,row);
          }
        }
        status();
        if(latest===previous)return;
        snapshot.value=String(latest);
        if(data){
          const summary=histMeta.querySelector('.inbox-history-summary');
          if(summary)summary.textContent='共 '+list.querySelectorAll('.inbox-history-item--reader').length+' 条读者消息 · '+list.children.length+' 条记录';
        }
        if(atEnd)body.scrollTop=body.scrollHeight;
      }
      async function poll(){
        if(stopped||!dlg.open||!form.isConnected){stop();return;}
        if(!document.hidden&&!histReplying){
          let after=Number(snapshot.value);
          for(const seq of pending.keys())after=Math.min(after,seq-1);
          const url='/dashboard/librarian/reply-updates?event_seq='+anchor+'&after_seq='+after+(caseId?'&case_id='+caseId:'');
          try{
            const res=await fetch(url,{credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{'X-Requested-With':'fetch'}});
            if(stopped)return;
            if([401,403,404].includes(res.status)){
              status('无法继续更新，请保留草稿并刷新页面');return;
            }
            if(!res.ok)throw new Error('http '+res.status);
            if(res.status===204)status();
            else{
              const update=await res.json();
              if(!stopped&&!histReplying&&dlg.open&&form.isConnected)append(update);
            }
          }catch(err){if(!stopped)status('新消息同步中断，正在重试');}
        }
        if(!stopped)timer=setTimeout(poll,2000);
      }
      timer=setTimeout(poll,2000);
    }
    """
    "var histCaseId='';"
    "function openInboxHistory(seq,triggerEl,opts){"
    "opts=opts||{};"
    "var seqNum=parseInt(String(seq||''),10);"
    "if(!isFinite(seqNum)||seqNum<1)return;"
    "var dlg=ensureHistoryDialog();"
    "if(!dlg)return;"
    "if(dlg.stopReaderWatch)dlg.stopReaderWatch();"
    "histSeq=seqNum;"
    "histCaseId=opts.caseId||'';"
    "if(!opts.keepOpen){"
    "var groupRow=!histCaseId&&triggerEl&&triggerEl.closest?triggerEl.closest('li.case-row--compact[data-inbox-seq]'):null;"
    "histBatchSeqs=groupRow?groupRow.getAttribute('data-batch-seqs')||'':'';"
    "histBatchSeq=groupRow?(groupRow.getAttribute('data-session-batch-seq')||groupRow.getAttribute('data-inbox-seq')||''):'';"
    "histReplying=false;"
    "histTrigger=triggerEl||null;"
    "clearNode(histMeta);clearNode(histBody);clearNode(histReply);"
    "if(histReply)histReply.hidden=true;"
    "if(histFootNote)histFootNote.textContent='';"
    "histBody.appendChild(mkEl('p','inbox-history-state','正在加载历史记录…'));"
    "if(typeof dlg.showModal==='function'){if(!dlg.open)dlg.showModal();}else{dlg.setAttribute('open','');}"
    "}"
    "histReqId+=1;var myHId=histReqId;"
    "if(histCtrl){try{histCtrl.abort();}catch(err){}}"
    "histCtrl=window.AbortController?new AbortController():null;"
    "var fetchOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};"
    "if(histCtrl)fetchOpts.signal=histCtrl.signal;"
    "fetch('/dashboard/librarian/inbox/'+encodeURIComponent(String(seqNum))+'/history?scope=session',fetchOpts)"
    ".then(function(res){"
    "if(res.status===404){return {__err:'未找到该消息的历史记录，请刷新列表后重试。'};}"
    "if(res.status===401||res.status===403){return {__err:'登录状态已过期，请刷新页面后重试。'};}"
    "if(!res.ok)throw new Error('http '+res.status);"
    "return res.json();"
    "})"
    ".then(function(data){"
    "if(myHId!==histReqId)return;"
    "if(data&&data.__err){clearNode(histBody);clearNode(histReply);if(histReply)histReply.hidden=true;histBody.appendChild(mkEl('p','inbox-history-state',data.__err));return;}"
    "renderHistoryData(data,opts);"
    "})"
    ".catch(function(err){"
    "if(err&&err.name==='AbortError')return;"
    "if(myHId!==histReqId)return;"
    "if(opts.keepOpen)return;"
    "clearNode(histBody);clearNode(histReply);if(histReply)histReply.hidden=true;"
    "var box=mkEl('div','inbox-history-error');"
    "box.appendChild(mkEl('p','inbox-history-state','历史记录加载失败，请稍后重试。'));"
    "var retry=mkEl('button','button button--quiet button--xs','重新加载');"
    "retry.type='button';"
    "retry.addEventListener('click',function(){openInboxHistory(seqNum,histTrigger,opts);});"
    "box.appendChild(retry);"
    "histBody.appendChild(box);"
    "});"
    "}"
    "function openInboxOperation(dlg,trigger){"
    "if(!dlg||dlg.open)return;"
    "trigger.focus();"
    "dlg.showModal();"
    "var fm=dlg.querySelector('form');"
    "if(fm){"
    "dlg.addEventListener('close',function(){"
    "if(dlg.open)return;"
    "fm.reset();"
    "if(fm.classList.contains('reply-form')){"
    "fm._replyImages=[];syncInlineReplyForm(fm);"
    "var fill=fm.querySelector('[data-fill-template]');if(fill)fill.disabled=true;"
    "}"
    "},{once:true});"
    "}"
    "var ta=dlg.querySelector('textarea[name=\"reply_text\"]');"
    "if(ta){"
    "addTemplatePicker(fm,ta,function(){syncInlineReplyForm(fm);});ta.focus();"
    "var list=mkEl('ol','inbox-history-list');"
    "fm.parentNode.insertBefore(list,fm);"
    "watchReaderMessages(dlg,fm,list,list,0,fm.action.split('/').slice(-2)[0],null);"
    "}"
    "}"
    "function handleOperation(target){"
    "var operation=target.closest('button.inbox-operation-trigger');"
    "if(operation){"
    "var menu=operation.closest('.inbox-operations-list');"
    "if(menu)menu.hidePopover();"
    "openInboxOperation(document.getElementById(operation.getAttribute('aria-controls')),menu?menu.previousElementSibling:operation);"
    "return true;"
    "}"
    "var closeOperation=target.closest('button[data-close-inbox-operation]');"
    "if(closeOperation)closeOperation.closest('dialog.inbox-operation-dialog').close();"
    "return !!closeOperation;"
    "}"
    "function onInboxClick(e){"
    "if(!ib||!e.target||!e.target.closest||handleOperation(e.target))return;"
    "var fillBtn=e.target.closest('button[data-fill-shadow]');"
    "if(fillBtn&&ib.contains(fillBtn)){"
    "var row=fillBtn.closest('[data-session-batch-seq]')||fillBtn.closest('li.case-row');"
    "var card=fillBtn.closest('.inbox-auto-reply');"
    "var body=card&&card.querySelector('.inbox-auto-reply-body');"
    "if(row&&body)openInboxHistory(row.getAttribute('data-session-batch-seq')||row.getAttribute('data-inbox-seq'),fillBtn,{focusReply:true,draft:body.textContent});"
    "return;"
    "}"
    "var a=e.target&&e.target.closest?e.target.closest('a[data-inbox-filter],.inbox-paging a[href]'):null;"
    "if(!a||!ib.contains(a)){"
    "var hBtn=e.target&&e.target.closest?e.target.closest('button[data-inbox-history-seq]'):null;"
    "if(hBtn&&ib.contains(hBtn)){"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "openInboxHistory(hBtn.getAttribute('data-inbox-history-seq'),hBtn,{focusReply:hBtn.hasAttribute('data-history-reply')});"
    "return;"
    "}"
    "var hRow=e.target&&e.target.closest?e.target.closest('li.case-row--compact[data-inbox-seq]'):null;"
    "if(hRow&&ib.contains(hRow)){"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "if(e.target.closest('a,button,summary,details,dialog,form,input,textarea,select,label,[popover],[data-media-full],.inbox-auto-reply-actions,.inbox-remediation-actions'))return;"
    "var selText=window.getSelection?String(window.getSelection()):'';"
    "if(selText&&selText.trim())return;"
    "openInboxHistory(hRow.getAttribute('data-inbox-seq'),hRow.querySelector('button[data-inbox-history-seq]')||hRow);"
    "}"
    "return;"
    "}"
    "if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "e.preventDefault();"
    "var isFilter=a.hasAttribute('data-inbox-filter');"
    "var prevFilter=curFilter(),prevBefore=curBefore(),prevPage=curPage();"
    "var targetFilter,targetBefore='',targetPage='',targetSize=curSize();"
    "if(isFilter){"
    "targetFilter=normFilter(a.getAttribute('data-inbox-filter'));"
    "if(targetFilter===prevFilter&&!prevBefore&&!prevPage&&!ib.classList.contains('is-loading'))return;"
    "}else{"
    "try{"
    "var u=new URL(a.href,location.href);"
    "targetFilter=normFilter(u.searchParams.get('inbox_filter'));"
    "targetBefore=u.searchParams.get('before')||'';"
    "targetPage=u.searchParams.get('inbox_page')||'';"
    "targetSize=u.searchParams.get('page_size')||targetSize;"
    "}catch(err){location.assign(a.href);return;}"
    "}"
    "var urls=buildUrls(targetFilter,targetBefore,targetPage,targetSize);"
    "if(isFilter){"
    "ib.querySelectorAll('a[data-inbox-filter]').forEach(function(btn){"
    "if(btn.getAttribute('data-inbox-filter')===targetFilter)btn.setAttribute('aria-current','true');"
    "else btn.removeAttribute('aria-current');"
    "});"
    "}"
    "if(history.replaceState)history.replaceState(null,'',urls.pageUrl);"
    "syncLinks(targetFilter);"
    "reqId+=1;var myId=reqId;"
    "if(ctrl){try{ctrl.abort();}catch(err){}ctrl=null;}"
    "var returningToLatest=(prevBefore||prevPage)&&!targetBefore&&!targetPage;"
    "var hit=returningToLatest?null:cache[urls.key];"
    "if(hit){"
    "swapFragment(hit.html,targetFilter);"
    "if(Date.now()-hit.ts<15000)return;"
    "}else{"
    "if(isFilter&&!prevBefore&&!prevPage){"
    "if(targetFilter==='unreplied'){"
    "ib.querySelectorAll('li[data-auto-replied=\"1\"],li[data-ignored=\"1\"],li[data-auto-handled=\"1\"]').forEach(function(li){li.hidden=true;});"
    "}else if(targetFilter==='hide_replied'){"
    "ib.querySelectorAll('li[data-auto-replied=\"1\"],li[data-staff-replied=\"1\"],li[data-ignored=\"1\"],li[data-handled=\"1\"]').forEach(function(li){li.hidden=true;});"
    "}"
    "}"
    "ib.classList.add('is-loading');"
    "ib.setAttribute('aria-busy','true');"
    "}"
    "ctrl=window.AbortController?new AbortController():null;"
    "var opts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};"
    "if(ctrl)opts.signal=ctrl.signal;"
    "fetch(urls.fragUrl,opts).then(function(res){"
    "if(!res.ok)throw new Error('http '+res.status);"
    "return res.text();"
    "}).then(function(html){"
    "if(myId!==reqId)return;"
    "cache[urls.key]={html:html,ts:Date.now()};"
    "if(!swapFragment(html,targetFilter))location.assign(urls.pageUrl);"
    "}).catch(function(err){"
    "if(err&&err.name==='AbortError')return;"
    "if(myId!==reqId)return;"
    "if(ib){ib.classList.remove('is-loading');ib.removeAttribute('aria-busy');}"
    "if(!hit)location.assign(urls.pageUrl);"
    "});"
    "}"
    "var autoTimer=null,autoInFlight=false,autoStopped=false,lastAutoAt=0,autoGen=0,autoCtrl=null;"
    "function scheduleAuto(){"
    "if(autoStopped)return;"
    "if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}"
    "if(document.hidden)return;"
    "autoTimer=setTimeout(autoRefresh,10000);"
    "}"
    "function autoRefresh(){"
    "if(autoStopped||autoInFlight||document.hidden)return;"
    "var sp=curSp(),v=sp.get('view')||'all';"
    "if(v==='feedback'){scheduleAuto();return;}"
    "var sh=sp.get('show')||'',f=curFilter(),sz=clampSize(curSize());"
    "var ip=curPage(),bf=curBefore();"
    "var onlyQ=v==='cases',onlyI=v==='inbox';"
    "var qBusy=onlyI||!q||isPanelBusy(q);"
    "var iBusy=onlyQ||!ib||isPanelBusy(ib);"
    "var uBusy=onlyI||!ubWrap||isPanelBusy(ubWrap);"
    "if(qBusy&&iBusy&&uBusy){scheduleAuto();return;}"
    "var fp=new URLSearchParams();"
    "if(v&&v!=='all')fp.set('view',v);"
    "if(sh==='all')fp.set('show','all');"
    "if(f!=='all')fp.set('inbox_filter',f);"
    "if(sz!==50)fp.set('page_size',String(sz));"
    "copyQueuePages(sp,fp);"
    "if(bf)fp.set('before',bf);else if(ip&&ip!=='1')fp.set('inbox_page',ip);"
    "if(onlyQ)fp.set('only','queue');else if(onlyI)fp.set('only','inbox');"
    "var url='/dashboard/librarian/lists-fragment'+(fp.toString()?'?'+fp.toString():'');"
    "var myAutoGen=autoGen,myListReqId=listReqId,search=location.search;"
    "if(autoCtrl){try{autoCtrl.abort();}catch(err){}}"
    "autoCtrl=window.AbortController?new AbortController():null;"
    "var aOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};"
    "if(autoCtrl)aOpts.signal=autoCtrl.signal;"
    "autoInFlight=true;lastAutoAt=Date.now();"
    "fetch(url,aOpts)"
    ".then(function(res){"
    "if(myAutoGen!==autoGen)return null;"
    "if(res.status===401||res.status===403){autoStopped=true;return null;}"
    "return res.ok?res.json():null;"
    "})"
    ".then(function(data){"
    "if(myAutoGen!==autoGen||myListReqId!==listReqId||search!==location.search||!data||typeof data!=='object')return;"
    "if(!onlyI){"
    "syncQueuePages(data);"
    "if(typeof data.open_total==='number')syncCasesCount(data.open_total);"
    "if(typeof data.urgent_html==='string')swapUrgentBanners(data.urgent_html,true);"
    "if(data.queue_html&&q&&!isPanelBusy(q)&&data.queue_html!==lastQueueHtml){"
    "swapQueuePanel(data.queue_html,true);"
    "}"
    "}"
    "if(!onlyQ&&data.inbox_html&&ib&&!isPanelBusy(ib)){"
    "cache[cacheKey(f,bf,ip,String(sz))]={html:data.inbox_html,ts:Date.now()};"
    "if(data.inbox_html!==lastInboxHtml){"
    "swapFragment(data.inbox_html,f,true);"
    "}"
    "}"
    "})"
    ".catch(function(){})"
    ".then(function(){"
    "if(myAutoGen!==autoGen)return;"
    "autoInFlight=false;autoCtrl=null;scheduleAuto();"
    "});"
    "}"
    "function bindDom(){"
    "queryDom();"
    "queueDirty=false;"
    "reqId+=1;"
    "if(ctrl){try{ctrl.abort();}catch(err){}ctrl=null;}"
    "if(enterTimer){clearTimeout(enterTimer);enterTimer=0;}"
    "listReqId+=1;"
    "if(listCtrl){try{listCtrl.abort();}catch(err){}listCtrl=null;}"
    "if(qEnterTimer){clearTimeout(qEnterTimer);qEnterTimer=0;}"
    "autoGen+=1;"
    "if(autoCtrl){try{autoCtrl.abort();}catch(err){}autoCtrl=null;}"
    "if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}"
    "autoInFlight=false;"
    "histTrigger=null;closeHistory();"
    "lbTrigger=null;closeLightbox();"
    "cache=Object.create(null);listsCache=Object.create(null);"
    "lastQueueHtml=null;lastInboxHtml=null;lastUrgentHtml=null;"
    "if(q){"
    "var pages={};"
    "queuePageKeys.forEach(function(k){"
    "var attr='data-'+k.replace('_','-'),el=document.querySelector('['+attr+']');"
    "pages[k]=el?Number(el.getAttribute(attr)):1;"
    "if(k==='closed_page'&&el)pages.show_closed=true;"
    "});"
    "syncQueuePages(pages);"
    "}"
    "bindViewTabs();"
    "if(ib)cache[cacheKey(curFilter(),curBefore(),curPage(),curSize())]={html:ib.innerHTML,ts:Date.now()};"
    "if(psCtrl&&!psCtrl._libBound){"
    "psCtrl._libBound=true;"
    "psCtrl.addEventListener('click',onPsClick);"
    "var psForm=psCtrl.querySelector('.page-size-form');"
    "if(psForm&&!psForm._libBound){"
    "psForm._libBound=true;"
    "psForm.addEventListener('submit',function(e){"
    "e.preventDefault();"
    "var inp=psForm.querySelector('input[name=\"page_size\"]');"
    "loadLists({pageSize:inp?inp.value:'50',explicitSize:true});"
    "});"
    "}"
    "}"
    "if(grid&&!grid._libBound){"
    "grid._libBound=true;"
    "grid.addEventListener('click',onGridClick);"
    "}"
    "if(ubWrap&&!ubWrap._libBound){"
    "ubWrap._libBound=true;"
    "ubWrap.addEventListener('click',onGridClick);"
    "}"
    "if(ib&&!ib._libBound){"
    "ib._libBound=true;"
    "ib.addEventListener('click',onInboxClick);"
    "ib.addEventListener('submit',function(e){"
    "var fm=e.target;if(!fm.querySelector('input[name=\"view\"]'))return;"
    "var p=curSp();"
    "queuePageKeys.forEach(function(k){"
    "var page=p.get(k)||'1',inp=fm.querySelector('input[name=\"'+k+'\"]');"
    "if(inp)inp.value=page;else if(page!=='1')appendHiddenField(fm,k,page);"
    "});"
    "});"
    "}"
    "openTargetCase();"
    "scheduleAuto();"
    "}"
    "if(document.addEventListener)document.addEventListener('visibilitychange',function(){"
    "if(document.hidden){if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}return;}"
    "if(!autoStopped&&(Date.now()-lastAutoAt)>5000)autoRefresh();else scheduleAuto();"
    "});"
    "if(window.addEventListener){"
    "window.addEventListener('dashboard:new-messages',function(){"
    "if(!autoStopped&&!document.hidden)autoRefresh();"
    "});"
    "window.addEventListener('dashboard:content-swapped',bindDom);"
    "window.addEventListener('hashchange',openTargetCase);"
    "}"
    "bindDom();"
    "})();"
)
_LIBRARIAN_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_LIBRARIAN_TABS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_EVAL_PROGRESS_SCRIPT = (
    "(function(){"
    "var timer=null,stopped=true,gen=0;"
    "function stop(){stopped=true;gen+=1;if(timer){clearTimeout(timer);timer=null;}}"
    "function start(){"
    "stop();"
    "var box=document.getElementById('eval-live-progress');"
    "if(!box||box.getAttribute('data-running')!=='1')return;"
    "stopped=false;var myGen=gen;"
    "var bar=document.getElementById('eval-prog-bar');"
    "var lbl=document.getElementById('eval-prog-label');"
    "var tm=document.getElementById('eval-prog-time');"
    "var ps=document.getElementById('eval-prog-pass');"
    "var fl=document.getElementById('eval-prog-fail');"
    "var inf=document.getElementById('eval-prog-infra');"
    "var lst=document.getElementById('eval-prog-last');"
    "var fd=document.getElementById('eval-prog-feed');"
    "function mk(tag,cls,txt){var el=document.createElement(tag);if(cls)el.className=cls;if(txt!==undefined)el.textContent=String(txt);return el;}"
    "function badgeCls(st){return st==='pass'?'badge good':(st==='infra_error'?'badge ochre':'badge urgent');}"
    "function badgeTxt(st){return st==='pass'?'PASS':(st==='infra_error'?'INFRA':'FAIL');}"
    "function render(j){"
    "var done=Number(j.completed||0),tot=Number(j.total_cases||0),pct=Number(j.pct||0);"
    "if(bar)bar.style.setProperty('--w',Math.max(0,Math.min(100,pct)).toFixed(1)+'%');"
    "if(lbl)lbl.textContent='已完成 '+done+' / '+tot+' 题（'+pct.toFixed(1)+'%）';"
    "var elap=Number(j.elapsed_seconds||0).toFixed(1);"
    "var eta=(j.eta_seconds!==null&&j.eta_seconds!==undefined)?' · 预计剩余约 '+Math.max(0,Math.round(Number(j.eta_seconds)))+'s':' · 计算预计耗时中…';"
    "if(tm)tm.textContent='已耗时 '+elap+'s'+eta;"
    "if(ps)ps.textContent='通过 '+Number(j.passed||0);"
    "if(fl)fl.textContent='失败 '+Number(j.failed||0);"
    "if(inf){var ic=Number(j.infra_errors||0);inf.textContent='infra_error '+ic;inf.className=ic>0?'badge urgent':'badge muted';}"
    "if(lst){lst.textContent=j.current_case_id?('最近完成：'+j.current_case_id+' · '+(j.current_question||'')+'（'+(j.last_stage_path||'完成')+'）'):'正在初始化模型客户端与隔离临时 SQLite…';}"
    "if(fd&&Array.isArray(j.recent_events)&&j.recent_events.length){"
    "var expanded=new Set();"
    "for(var li of fd.children){var item=li.firstChild;if(item&&item.open)expanded.add(item.id);}"
    "while(fd.firstChild)fd.removeChild(fd.firstChild);"
    "j.recent_events.slice(0,8).forEach(function(ev){"
    "var li=mk('li'),row=mk('details','compact-item'),head=mk('summary'),label=mk('span');"
    "row.id='eval-recent-'+String(ev.case_id||'');row.open=expanded.has(row.id);"
    "var q=ev.question||'（无文本）';"
    "label.appendChild(mk('span',badgeCls(ev.status),badgeTxt(ev.status)));"
    "label.appendChild(mk('span','',' '+(ev.case_id||'')+' · '+q));"
    "head.appendChild(label);row.appendChild(head);"
    "var body=mk('div','compact-body');"
    "body.appendChild(mk('div','',q));"
    "var ms=(ev.duration_ms!==null&&ev.duration_ms!==undefined)?Math.round(Number(ev.duration_ms))+' ms':'—';"
    "body.appendChild(mk('span','panel-note',(ev.stage_path||'—')+' · '+ms));"
    "row.appendChild(body);li.appendChild(row);fd.appendChild(li);"
    "});"
    "}"
    "}"
    "function schedule(){if(!stopped&&myGen===gen){timer=setTimeout(poll,1500);}}"
    "function poll(){"
    "if(stopped||myGen!==gen)return;"
    "fetch('/dashboard/eval/status',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){"
    "if(myGen!==gen)return null;"
    "if(r.status===401||r.status===403||r.status===404){stop();return null;}"
    "return r.ok?r.json():null;"
    "})"
    ".then(function(d){"
    "if(stopped||myGen!==gen)return;"
    "if(!d){schedule();return;}"
    "if(d.running&&d.job){render(d.job);schedule();return;}"
    "stop();"
    "if(d.job&&d.job.status==='failed'){"
    "var errQ=d.job.error?('&msg='+encodeURIComponent(String(d.job.error).slice(0,160))):'';"
    "location.href='/dashboard/eval?tab=runs&result=eval-failed'+errQ;return;"
    "}"
    "var rid=d.latest_report_id?('&report_id='+encodeURIComponent(d.latest_report_id)):'';"
    "location.href='/dashboard/eval?tab=runs&result=eval-done'+rid;"
    "}).catch(function(){if(!stopped&&myGen===gen)schedule();});"
    "}"
    "poll();"
    "}"
    "if(typeof window!=='undefined'&&window.addEventListener){"
    "window.addEventListener('dashboard:content-swapped',start);"
    "window.addEventListener('change',function(e){"
    "var input=e.target;"
    "if(input.id==='eval-case-msg-type')input.form.elements.namedItem('question').required=input.value==='text';"
    "});"
    "}"
    "start();"
    "})();"
)
_EVAL_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_EVAL_PROGRESS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_THEME_SWITCH_SCRIPT = (
    "(function(){"
    "var f=document.querySelector('.theme-switcher');"
    "if(!f)return;"
    "var r=document.documentElement;"
    "var btns=[].slice.call(f.querySelectorAll('button[name=\"theme\"]'));"
    "var last='',timer=0;"
    "btns.forEach(function(b){b.addEventListener('click',function(){last=b.value;});});"
    "function updateMeta(t){"
    "var cs=document.querySelector('meta[name=\"color-scheme\"]');"
    "if(cs)cs.setAttribute('content',t==='system'?'light dark':t);"
    "var hd=document.head;"
    "if(!hd)return;"
    "var metas=[].slice.call(document.querySelectorAll('meta[name=\"theme-color\"]'));"
    "if(t==='system'){"
    "metas.forEach(function(m){if(m.parentNode)m.parentNode.removeChild(m);});"
    "var ml=document.createElement('meta');ml.setAttribute('name','theme-color');ml.setAttribute('content','#f1ede3');ml.setAttribute('media','(prefers-color-scheme: light)');hd.appendChild(ml);"
    "var md=document.createElement('meta');md.setAttribute('name','theme-color');md.setAttribute('content','#1a1917');md.setAttribute('media','(prefers-color-scheme: dark)');hd.appendChild(md);"
    "}else{"
    "var col=t==='dark'?'#1a1917':'#f1ede3';"
    "var tc=null;"
    "metas.forEach(function(m){if(!tc&&!m.getAttribute('media')){tc=m;}else if(m.parentNode){m.parentNode.removeChild(m);}});"
    "if(!tc){tc=document.createElement('meta');tc.setAttribute('name','theme-color');hd.appendChild(tc);}"
    "tc.setAttribute('content',col);"
    "}"
    "}"
    "function apply(t){"
    "if(t!=='light'&&t!=='dark'&&t!=='system')t='system';"
    "var swap=function(){"
    "r.classList.add('theme-switching');"
    "r.setAttribute('data-theme',t);"
    "btns.forEach(function(b){b.setAttribute('aria-pressed',b.value===t?'true':'false');});"
    "updateMeta(t);"
    "clearTimeout(timer);"
    "timer=setTimeout(function(){r.classList.remove('theme-switching');},260);"
    "};"
    "var reduced=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;"
    "if(document.startViewTransition&&!reduced){try{document.startViewTransition(swap);}catch(e){swap();}}else{swap();}"
    "}"
    "f.addEventListener('submit',function(e){"
    "var t=(e.submitter&&e.submitter.value)||last;"
    "if(!t)return;"
    "e.preventDefault();"
    "if(r.getAttribute('data-theme')===t)return;"
    "apply(t);"
    "var body=new URLSearchParams();"
    "body.set('theme',t);"
    "var nx=f.querySelector('input[name=\"next\"]');"
    "if(nx&&nx.value)body.set('next',nx.value);"
    "if(window.fetch){"
    "fetch(f.action,{"
    "method:'POST',"
    "credentials:'same-origin',"
    "headers:{'Content-Type':'application/x-www-form-urlencoded','X-Requested-With':'fetch'},"
    "body:body.toString()"
    "}).catch(function(){});"
    "}"
    "});"
    "})();"
)
_THEME_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_THEME_SWITCH_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_SOFT_NAV_SCRIPT = ACTION_DIALOG_SCRIPT + (
    "(function(){"
    "if(!window.fetch||!window.DOMParser)return;"
    "var LINK_SEL='.view-tabs a[href],.rag-tabs a[href],.case-filter-toggle a[href],.logs-kpi-strip a[href],.logs-paging a[href],.logs-trace-banner a[href],.log-corr-chip[href],.eval-history-link[href],.eval-filter-bar a[href],.rag-search-form a[href],.inbox-paging a[href],a[data-soft-nav]';"
    "var FORM_SEL='form.logs-filter-form,form.eval-filter-bar,form.rag-search-form,form[data-soft-nav]';"
    "var cache=Object.create(null),cacheOrder=[],reqId=0,ctrl=null,enterTimer=0,focusVersion=0;"
    "document.addEventListener('focusin',function(){focusVersion+=1;});"
    "function clearCache(){cache=Object.create(null);cacheOrder=[];}"
    "function putCache(k,html){"
    "if(!cache[k])cacheOrder.push(k);"
    "cache[k]={html:html,ts:Date.now()};"
    "while(cacheOrder.length>24){var old=cacheOrder.shift();if(old!==k)delete cache[old];}"
    "}"
    "function sameRoute(url){"
    "try{var u=new URL(url,location.href);return u.origin===location.origin&&u.pathname===location.pathname;}catch(e){return false;}"
    "}"
    "function normUrl(url){"
    "var u=new URL(url,location.href);"
    "return u.pathname+(u.search||'')+(u.hash||'');"
    "}"
    "function optimisticActive(a){"
    "var tabs=a.closest('.view-tabs,.rag-tabs');"
    "if(tabs){tabs.querySelectorAll('a[href]').forEach(function(el){if(el===a)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');});return;}"
    "var tog=a.closest('.case-filter-toggle');"
    "if(tog){tog.querySelectorAll('a[href]').forEach(function(el){if(el===a)el.setAttribute('aria-current','true');else el.removeAttribute('aria-current');});return;}"
    "if(a.classList.contains('eval-history-link')){"
    "document.querySelectorAll('.eval-history-link').forEach(function(el){if(el===a)el.setAttribute('aria-current','true');else el.removeAttribute('aria-current');});return;"
    "}"
    "if(a.classList.contains('logs-kpi')){"
    "document.querySelectorAll('.logs-kpi').forEach(function(el){"
    "var on=el===a;el.classList.toggle('logs-kpi--active',on);"
    "if(on)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');"
    "});"
    "}"
    "}"
    "function swapMain(html,url,push,focusVersionAtNavigation){"
    "var cur=document.getElementById('main-content');"
    "if(!cur)return false;"
    "var doc=new DOMParser().parseFromString(html,'text/html');"
    "var next=doc.getElementById('main-content');"
    "if(!next)return false;"
    "var curHead=cur.firstElementChild,nextHead=next.firstElementChild;"
    "var keepHead=curHead&&nextHead&&curHead.classList.contains('page-head')&&nextHead.classList.contains('page-head');"
    "var inserted=[];"
    "if(keepHead){"
    "var curMeta=curHead.querySelector('.page-meta'),nextMeta=nextHead.querySelector('.page-meta');"
    "if(curMeta&&nextMeta&&curMeta.innerHTML!==nextMeta.innerHTML)curMeta.innerHTML=nextMeta.innerHTML;"
    "while(curHead.nextSibling)cur.removeChild(curHead.nextSibling);"
    "var n=nextHead.nextSibling;"
    "while(n){var nxt=n.nextSibling;cur.appendChild(n);if(n.nodeType===1)inserted.push(n);n=nxt;}"
    "}else{"
    "while(cur.firstChild)cur.removeChild(cur.firstChild);"
    "while(next.firstChild){var ch=next.firstChild;cur.appendChild(ch);if(ch.nodeType===1)inserted.push(ch);}"
    "}"
    "if(doc.title)document.title=doc.title;"
    "var tn=document.querySelector('.theme-switcher input[name=\"next\"]');if(tn)tn.value=url;"
    "cur.classList.remove('view-swap-loading');"
    "cur.removeAttribute('aria-busy');"
    "clearTimeout(enterTimer);"
    "var animTargets=[];"
    "inserted.forEach(function(el){"
    "if(el.matches&&el.matches('.dashboard-grid,.eval-grid,.rag-section,.panel,.logs-page')){animTargets.push(el);}"
    "});"
    "animTargets.forEach(function(el){el.classList.add('view-swap-enter');});"
    "if(animTargets.length){enterTimer=setTimeout(function(){animTargets.forEach(function(el){el.classList.remove('view-swap-enter');});},180);}"
    "if(push&&history.pushState)history.pushState({softNav:true},'',url);"
    "if(focusVersionAtNavigation!==null&&focusVersionAtNavigation===focusVersion){var title=document.getElementById('page-title');if(title&&title.focus)title.focus({preventScroll:true});}"
    "try{window.dispatchEvent(new CustomEvent('dashboard:content-swapped',{detail:{url:url}}));}catch(e){}"
    "return true;"
    "}"
    "function navigate(url,push,keyboard){"
    "var focusVersionAtNavigation=keyboard?focusVersion:null;"
    "var cur=document.getElementById('main-content');"
    "if(!cur){location.assign(url);return;}"
    "var key=normUrl(url);"
    # Viewing a feedback page acknowledges the replies in its response.
    "var cacheable=location.pathname!=='/dashboard/staff-feedback';"
    "var hit=cacheable&&cache[key];"
    "if(hit&&Date.now()-hit.ts<15000){"
    "if(swapMain(hit.html,key,push,focusVersionAtNavigation))return;"
    "}"
    "cur.classList.add('view-swap-loading');"
    "cur.setAttribute('aria-busy','true');"
    "reqId+=1;var myId=reqId;"
    "if(ctrl){try{ctrl.abort();}catch(e){}}"
    "ctrl=window.AbortController?new AbortController():null;"
    "var opts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};"
    "if(ctrl)opts.signal=ctrl.signal;"
    "fetch(key,opts).then(function(res){"
    "if(!res.ok)throw new Error('http '+res.status);"
    "if(res.url&&!sameRoute(res.url)){location.assign(res.url);return null;}"
    "return res.text();"
    "}).then(function(html){"
    "if(html===null||myId!==reqId)return;"
    "if(cacheable)putCache(key,html);"
    "if(!swapMain(html,key,push,focusVersionAtNavigation))location.assign(key);"
    "}).catch(function(err){"
    "if(err&&err.name==='AbortError')return;"
    "if(myId!==reqId)return;"
    "cur.classList.remove('view-swap-loading');"
    "cur.removeAttribute('aria-busy');"
    "location.assign(key);"
    "});"
    "}"
    "document.addEventListener('click',function(e){"
    "if(e.defaultPrevented||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;"
    "var a=e.target&&e.target.closest?e.target.closest(LINK_SEL):null;"
    "if(!a||a.target||a.hasAttribute('download'))return;"
    "if(!sameRoute(a.href))return;"
    "e.preventDefault();"
    "var target=normUrl(a.href);"
    "var cur=document.getElementById('main-content');"
    "if(target===normUrl(location.href)&&(!cur||!cur.classList.contains('view-swap-loading')))return;"
    "optimisticActive(a);"
    "navigate(target,true,e.detail===0);"
    "});"
    "document.addEventListener('submit',function(e){"
    "if(e.defaultPrevented)return;"
    "var form=e.target;"
    "if(!form||!form.tagName||form.tagName!=='FORM')return;"
    "var method=String(form.getAttribute('method')||'get').toLowerCase();"
    "if(method!=='get'){clearCache();return;}"
    "if(!form.matches||!form.matches(FORM_SEL))return;"
    "var act=form.getAttribute('action')||location.pathname;"
    "if(!sameRoute(act))return;"
    "e.preventDefault();"
    "var u=new URL(act,location.href);"
    "var sp=new URLSearchParams();"
    "if(window.FormData){"
    "new FormData(form).forEach(function(v,k){if(typeof v==='string'&&v!=='')sp.append(k,v);});"
    "}"
    "var qs=sp.toString();"
    "navigate(u.pathname+(qs?'?'+qs:''),true);"
    "});"
    "window.addEventListener('popstate',function(){"
    "navigate(normUrl(location.href),false);"
    "});"
    "})();"
)
_SOFT_NAV_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_SOFT_NAV_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_RAG_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(RAG_DRAWER_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_MONITOR_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(MONITOR_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_LOGS_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(LOGS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
_STAFF_FEEDBACK_SCRIPT_SHA256 = STAFF_FEEDBACK_SCRIPT_SHA256
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; script-src 'none'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "strict-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Vary": "Authorization, Cookie",
}


def _csp_headers(
    *script_hashes: str,
    img_src: str = "img-src 'self' data:",
    media_src: str = "",
) -> dict[str, str]:
    if _SOFT_NAV_SCRIPT_SHA256 in script_hashes:
        script_hashes += (CHAT_SCRIPT_SHA256,)
    script_src = " ".join(f"'sha256-{h}'" for h in script_hashes) if script_hashes else "'none'"
    media_part = f"; {media_src}" if media_src else ""
    return {
        **_SECURITY_HEADERS,
        "Content-Security-Policy": (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"{img_src}{media_part}; script-src {script_src}; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }


_THEME_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256)
_PAGE_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256)
_ADMIN_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _ADMIN_SCRIPT_SHA256)
_USERS_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _USERS_SCRIPT_SHA256)
_FLOW_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256, FLOW_SCRIPT_SHA256)
_LIBRARIAN_SECURITY_HEADERS = _csp_headers(
    _THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256, _LIBRARIAN_SCRIPT_SHA256,
)
_EVAL_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _EVAL_SCRIPT_SHA256)
_RAG_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _RAG_SCRIPT_SHA256)
_MONITOR_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, ANNOUNCEMENT_MODAL_SCRIPT_SHA256, _MONITOR_SCRIPT_SHA256)
_LOGS_SECURITY_HEADERS = _csp_headers(_THEME_SCRIPT_SHA256, _SOFT_NAV_SCRIPT_SHA256, NOTICE_TOAST_SCRIPT_SHA256, NOTIFICATION_SCRIPT_SHA256, _LOGS_SCRIPT_SHA256)
_STAFF_FEEDBACK_SECURITY_HEADERS = _csp_headers(
    _THEME_SCRIPT_SHA256,
    _SOFT_NAV_SCRIPT_SHA256,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT_SHA256,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    _STAFF_FEEDBACK_SCRIPT_SHA256,
    img_src="img-src 'self' data: blob:",
    media_src="media-src 'self' blob:",
)
_TRASH_ICON_SVG = (
    '<svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M2.5 4h11"/>'
    '<path d="M6 4V2.5h4V4"/>'
    '<path d="M4 4l.7 9.2a1 1 0 0 0 1 .8h4.6a1 1 0 0 0 1-.8L12 4"/>'
    '<path d="M6.6 7v4.2M9.4 7v4.2"/>'
    "</svg>"
)
_STU_LOGO_COLOR_URL = "/dashboard/static/assets/stu-logo-color.png"
_STU_LOGO_WHITE_URL = "/dashboard/static/assets/stu-logo-white.png"
_FAVICON_DATA_URI = _STU_LOGO_COLOR_URL
_MAX_FORM_BYTES = 4096
_MAX_RICH_FORM_BYTES = 65536
_MAX_UPLOAD_REQUEST_BYTES = 4 * 1024 * 1024
_MAX_IDENTIFIER_LENGTH = 255
_MAX_NOTE_LENGTH = 500
_MAX_SQLITE_INTEGER = 2**63 - 1


def _inbox_batch_seqs(form: Mapping[str, str]) -> tuple[int, ...] | None:
    """Missing means single message. Never downgrade an invalid group to a single action."""
    raw = form.get("batch_seqs")
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18})+", raw):
        return ()
    seqs = tuple(map(int, raw.split(",")))
    if seqs[-1] > _MAX_SQLITE_INTEGER or any(a >= b for a, b in zip(seqs, seqs[1:])):
        return ()
    return seqs


def _reply_reader_event_snapshot(form: Mapping[str, str]) -> int | None:
    raw = form.get("reader_event_snapshot")
    if raw is None:
        return None
    if re.fullmatch(r"0|[1-9][0-9]{0,18}", raw):
        seq = int(raw)
        if seq <= _MAX_SQLITE_INTEGER:
            return seq
    return -1


_VALID_LIBRARIAN_VIEWS = frozenset({"all", "cases", "inbox", "feedback"})
_LIBRARIAN_QUEUE_PAGE_KEYS = ("cases_page", "emergency_page", "closed_page")
_VALID_PRESET_TABS = frozenset({"draft", "published", "rejected", "active"})

PresetLlmFn = Callable[[str, str], dict[str, Any]]


@dataclass(frozen=True)
class _DashboardSettings:
    public_origin: str | None
    admin_password: str
    librarian_password: str
    sso_enabled: bool

    @property
    def enabled(self) -> bool:
        return bool(self.public_origin and (self.admin_password or self.librarian_password))


def _find_stylesheet_path() -> Path | None:
    root = Path(__file__).resolve().parents[1]
    candidates = (
        root / "dashboard.css",
        root / "docs" / "dashboard-demo" / "dashboard.css",
        Path(__file__).with_name("dashboard.css"),
    )
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


@lru_cache(maxsize=64)
def _minify_css(css_text: str) -> str:
    stripped = re.sub(r"@charset\s+[^;]+;\s*", "", css_text)
    stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL)
    stripped = re.sub(r"\s+", " ", stripped)
    stripped = re.sub(r"\s*([{}:;,>~])\s*", r"\1", stripped)
    stripped = stripped.replace(";}", "}")
    return stripped.strip()


_DASHBOARD_STYLE_PARTS = (
    "shell.css",
    "metrics-and-panels.css",
    "librarian-queue.css",
    "inbox-list.css",
    "inbox-history.css",
    "admin-overview.css",
    "accounts-and-presets.css",
    "login-and-responsive.css",
    "notifications-and-maintenance.css",
    "announcements.css",
    "message-media.css",
    "feedback-dialog.css",
    "staff-feedback.css",
)


@lru_cache(maxsize=4)
def _load_stylesheet_cached(files: tuple[tuple[Path, int, int], ...]) -> bytes:
    return b"".join(path.read_bytes() for path, _, _ in files)


def _load_stylesheet(path: Path) -> bytes:
    root = Path(__file__).resolve().parents[1]
    files = (path,)
    if path in (root / "dashboard.css", root / "docs" / "dashboard-demo" / "dashboard.css"):
        styles = Path(__file__).with_name("assets") / "dashboard_styles"
        files += tuple(styles / name for name in _DASHBOARD_STYLE_PARTS)
    return _load_stylesheet_cached(tuple((file, stat.st_mtime_ns, stat.st_size) for file in files if (stat := file.stat())))


def _inline_css_tag(*, extra_css: str = "") -> str:
    extra_min = _minify_css(extra_css) if extra_css else ""
    stylesheet = _find_stylesheet_path()
    if stylesheet is None:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    try:
        minified = _minify_css(_load_stylesheet(stylesheet).decode("utf-8"))
    except OSError:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    if not minified:
        link = '<link rel="stylesheet" href="/dashboard/static/dashboard.css">'
        return f"{link}<style>{extra_min}</style>" if extra_min else link
    return f"<style>{minified}{extra_min}</style>"


_DASHBOARD_SERIF_FONT = "noto-serif-sc-600-subset.woff2"
_DASHBOARD_VERSIONED_SERIF_FONT = re.compile(r"noto-serif-sc-600-subset-[0-9a-f]{64}\.woff2\Z")
_DASHBOARD_FONT_URL = re.compile(r'url\("/dashboard/static/fonts/([^"]+)"\)')
# Exact-filename whitelist for /dashboard/static/fonts/{name} -> media type.
_DASHBOARD_FONT_FILES: dict[str, str] = {_DASHBOARD_SERIF_FONT: "font/woff2"}
# Exact-filename whitelist for /dashboard/static/assets/{name} -> media type.
_DASHBOARD_ASSET_FILES: dict[str, str] = {
    "stu-logo-color.png": "image/png",
    "stu-logo-white.png": "image/png",
}
_FONT_HEADERS = {
    "Cache-Control": "public, max-age=2592000, immutable",
    "X-Content-Type-Options": "nosniff",
}
_FONT_REVALIDATE_HEADERS = {
    **_FONT_HEADERS,
    "Cache-Control": "public, no-cache",
}


def _find_asset_path(name: str) -> Path | None:
    if name not in _DASHBOARD_ASSET_FILES:
        return None
    candidate = Path(__file__).with_name("assets") / name
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    except OSError:
        return None
    return None


@lru_cache(maxsize=8)
def _load_asset_cached(path_str: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return Path(path_str).read_bytes()


def _normalize_theme(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    return cleaned if cleaned in _VALID_THEMES else "system"


def _theme_from_request(request: Request) -> str:
    return _normalize_theme(request.cookies.get(_THEME_COOKIE_NAME))


def _page_size_from_request(request: Request) -> tuple[int, bool]:
    raw_query = request.query_params.get("page_size")
    if raw_query is not None and raw_query.strip():
        return normalize_page_size(raw_query, default=PAGE_SIZE), True
    raw_cookie = request.cookies.get(_PAGE_SIZE_COOKIE_NAME)
    if raw_cookie is not None and raw_cookie.strip():
        return normalize_page_size(raw_cookie, default=PAGE_SIZE), False
    return PAGE_SIZE, False


def _parse_positive_page(raw: str | None, *, maximum: int = 10000) -> int:
    try:
        parsed = int(str(raw or "").strip())
    except ValueError:
        return 1
    return max(1, min(parsed, maximum))


def _parse_inbox_page(raw: str | None) -> tuple[int, int | None]:
    # The page and anchor travel together through inbox navigation and polling.
    raw_page, _, raw_seq = (raw or "").partition(":")
    if raw_seq:
        try:
            through_seq = int(raw_seq)
        except ValueError:
            through_seq = 0
        if 1 <= through_seq <= _MAX_SQLITE_INTEGER:
            page = _parse_positive_page(raw_page)
            return page, through_seq if page > 1 else None
    return _parse_positive_page(raw), None


def _current_path_from_request(request: Request, *, default: str = "/dashboard/librarian") -> str:
    raw = request.url.path
    if request.url.query:
        raw = f"{raw}?{request.url.query}"
    return _safe_next_path(raw, default=default)


def _theme_meta_tags(theme: str) -> str:
    safe_theme = _normalize_theme(theme)
    if safe_theme == "dark":
        return (
            '  <meta name="color-scheme" content="dark">\n'
            '  <meta name="theme-color" content="#1a1917">'
        )
    if safe_theme == "light":
        return (
            '  <meta name="color-scheme" content="light">\n'
            '  <meta name="theme-color" content="#f1ede3">'
        )
    return (
        '  <meta name="color-scheme" content="light dark">\n'
        '  <meta name="theme-color" content="#f1ede3" media="(prefers-color-scheme: light)">\n'
        '  <meta name="theme-color" content="#1a1917" media="(prefers-color-scheme: dark)">'
    )


def _render_brand_logo(size: int = 32) -> str:
    return (
        '<span class="brand-mark" aria-hidden="true">'
        f'<img class="brand-logo brand-logo--light" src="{_STU_LOGO_COLOR_URL}" alt="" width="{size}" height="{size}">'
        f'<img class="brand-logo brand-logo--dark" src="{_STU_LOGO_WHITE_URL}" alt="" width="{size}" height="{size}">'
        "</span>"
    )


def _font_candidates(name: str) -> tuple[Path, ...]:
    root = Path(__file__).resolve().parents[1]
    return (
        root / "fonts" / name,
        root / "docs" / "dashboard-demo" / "fonts" / name,
        Path(__file__).with_name("fonts") / name,
    )


def _find_font_path(name: str) -> Path | None:
    if (
        name not in _DASHBOARD_FONT_FILES
        and not _DASHBOARD_VERSIONED_SERIF_FONT.fullmatch(name)
    ):
        return None
    for candidate in _font_candidates(name):
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


@lru_cache(maxsize=4)
def _load_font_cached(path_str: str, mtime_ns: int, size: int) -> bytes:
    del mtime_ns, size
    return Path(path_str).read_bytes()


def _font_preload_tag() -> str:
    font_name = _DASHBOARD_SERIF_FONT
    stylesheet = _find_stylesheet_path()
    if stylesheet is not None:
        try:
            css = _minify_css(_load_stylesheet(stylesheet).decode("utf-8"))
        except OSError:
            return ""
        match = _DASHBOARD_FONT_URL.search(css)
        if match is None:
            return ""
        font_name = match.group(1)
    if _find_font_path(font_name) is None:
        return ""
    return (
        f'<link rel="preload" href="/dashboard/static/fonts/{font_name}" '
        'as="font" type="font/woff2" crossorigin>'
    )


def _format_origin(host: str, port: int | None) -> str:
    normalized_host = host.lower()
    if ":" in normalized_host and not normalized_host.startswith("["):
        normalized_host = f"[{normalized_host}]"
    port_suffix = f":{port}" if port is not None and port != 443 else ""
    return f"https://{normalized_host}{port_suffix}"


def _normalize_https_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return _format_origin(parsed.hostname, port)


def _origin_from_host(value: str) -> str | None:
    try:
        parsed = urlsplit(f"//{value}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    return _format_origin(parsed.hostname, port)


def _secure_public_request(request: Request, settings: _DashboardSettings) -> bool:
    return bool(
        settings.enabled
        and settings.public_origin
        and request.url.scheme.lower() == "https"
        and _origin_from_host(request.headers.get("host", "")) == settings.public_origin
    )


def _safe_next_path(value: str, *, default: str = "/dashboard/librarian") -> str:
    raw = (value or "").strip()
    if raw.startswith("/dashboard/") and not raw.startswith("//") and "\r" not in raw and "\n" not in raw:
        return raw
    return default


def _plain_error(
    status_code: int,
    detail: str,
    *,
    challenge: str = "",
    extra_headers: Mapping[str, str] | None = None,
) -> PlainTextResponse:
    headers = dict(_SECURITY_HEADERS)
    if challenge:
        headers["WWW-Authenticate"] = challenge
    if extra_headers:
        headers.update(extra_headers)
    return PlainTextResponse(detail, status_code=status_code, headers=headers)


def _store_from_request(request: Request) -> SupportStore | None:
    pipeline = getattr(request.app.state, "support_pipeline", None)
    store = getattr(pipeline, "store", None)
    return store if isinstance(store, SupportStore) else None


def _log_retention_policy_from_request(request: Request) -> tuple[float, float, int]:
    pipeline = getattr(request.app.state, "support_pipeline", None)
    raw_retention = getattr(pipeline, "log_retention_seconds", None)
    raw_debug_retention = getattr(pipeline, "log_debug_retention_seconds", None)
    raw_max_rows = getattr(pipeline, "log_max_rows", None)
    retention_seconds = (
        max(60.0, float(raw_retention))
        if isinstance(raw_retention, (int, float))
        and not isinstance(raw_retention, bool)
        and math.isfinite(raw_retention)
        else DEFAULT_LOG_RETENTION_SECONDS
    )
    debug_retention_seconds = (
        max(60.0, float(raw_debug_retention))
        if isinstance(raw_debug_retention, (int, float))
        and not isinstance(raw_debug_retention, bool)
        and math.isfinite(raw_debug_retention)
        else DEFAULT_LOG_DEBUG_RETENTION_SECONDS
    )
    max_rows = (
        max(100, int(raw_max_rows))
        if isinstance(raw_max_rows, int) and not isinstance(raw_max_rows, bool)
        else DEFAULT_LOG_MAX_ROWS
    )
    return retention_seconds, debug_retention_seconds, max_rows


def _responder_from_request(request: Request) -> Any:
    return getattr(request.app.state, "support_responder", None)


@dataclass(eq=False, slots=True)
class _LoginAttempt:
    timestamp: float
    pending: bool


class _LoginRateLimiter:
    """Per-router sliding window for failed and pending attempts by IP and IP+username."""

    def __init__(
        self,
        *,
        max_failures: int = 10,
        window_seconds: float = 300.0,
        max_keys: int = 4096,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = float(window_seconds)
        self.max_keys = max(64, int(max_keys))
        self._buckets: dict[str, list[_LoginAttempt]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _keys(client_ip: str, username: str) -> tuple[str | None, str | None]:
        clean_user = username.strip().lower()
        return (
            f"ip:{client_ip}" if client_ip else None,
            f"ip_user:{client_ip}:{clean_user}" if clean_user else None,
        )

    def _prune(self, key: str, now: float) -> list[_LoginAttempt]:
        hits = self._buckets.get(key)
        if hits is None:
            return []
        cutoff = now - self.window_seconds
        expired = 0
        while expired < len(hits) and hits[expired].timestamp <= cutoff:
            expired += 1
        if expired:
            del hits[:expired]
            if not hits:
                self._buckets.pop(key)
        return hits

    def _evict_if_full(self, ts: float, *, keys: tuple[str, ...]) -> bool:
        missing = sum(key not in self._buckets for key in keys)
        if len(self._buckets) + missing <= self.max_keys:
            return True
        cutoff = ts - self.window_seconds
        stale = [key for key, hits in self._buckets.items() if hits[-1].timestamp <= cutoff]
        for key in stale:
            self._buckets.pop(key)
        # Evict oldest non-limited buckets before active bans, and keep live reservations charged.
        while len(self._buckets) + missing > self.max_keys:
            victim = min(
                (
                    key for key, hits in self._buckets.items()
                    if key not in keys and not any(hit.pending and hit.timestamp > cutoff for hit in hits)
                ),
                key=lambda key: (
                    len(self._buckets[key]) >= self.max_failures,
                    self._buckets[key][-1].timestamp,
                ),
                default=None,
            )
            if victim is None:
                return False
            self._buckets.pop(victim)
        return True

    def _append_attempt(
        self, client_ip: str, username: str, now: float | None, *, pending: bool
    ) -> _LoginAttempt | None:
        ts = time.monotonic() if now is None else float(now)
        keys = tuple(key for key in self._keys(client_ip, username) if key is not None)
        buckets = tuple(self._prune(key, ts) for key in keys)
        if pending and any(len(hits) >= self.max_failures for hits in buckets):
            return None
        if not self._evict_if_full(ts, keys=keys):
            return None
        attempt = _LoginAttempt(ts, pending)
        for key, hits in zip(keys, buckets):
            hits.append(attempt)
            self._buckets[key] = hits
        return attempt

    def is_limited(self, *, client_ip: str, username: str, now: float | None = None) -> bool:
        with self._lock:
            ts = time.monotonic() if now is None else float(now)
            return any(
                len(self._prune(key, ts)) >= self.max_failures
                for key in self._keys(client_ip, username) if key is not None
            )

    def reserve_attempt(
        self, *, client_ip: str, username: str, now: float | None = None
    ) -> _LoginAttempt | None:
        with self._lock:
            return self._append_attempt(client_ip, username, now, pending=True)

    def record_failure(
        self, *, client_ip: str, username: str, now: float | None = None,
        reservation: _LoginAttempt | None = None,
    ) -> None:
        with self._lock:
            if reservation is None:
                self._append_attempt(client_ip, username, now, pending=False)
            else:
                reservation.pending = False

    def release_attempt(
        self, *, client_ip: str, username: str, reservation: _LoginAttempt | None,
        clear_user_failures: bool = False,
    ) -> None:
        ip_key, user_key = self._keys(client_ip, username)
        with self._lock:
            for key in (ip_key, user_key):
                if key is None or not (hits := self._buckets.get(key)):
                    continue
                clear_failures = clear_user_failures and key == user_key
                remaining = [
                    hit for hit in hits if hit is not reservation and (hit.pending or not clear_failures)
                ]
                if remaining:
                    self._buckets[key] = remaining
                else:
                    self._buckets.pop(key)

    def record_success(
        self, *, client_ip: str, username: str, reservation: _LoginAttempt | None = None
    ) -> None:
        self.release_attempt(
            client_ip=client_ip, username=username, reservation=reservation, clear_user_failures=True
        )


def _client_ip_from_request(request: Request) -> str:
    client = request.client
    return str(client.host or "").strip() if client is not None else ""


def _awaiting_permissions(principal: DashboardPrincipal) -> bool:
    # Legacy local accounts can use staff feedback without business permissions.
    return principal.source == "roster" and not principal.is_admin and not principal.permissions


def _awaiting_department(principal: DashboardPrincipal) -> bool:
    return principal.source == "roster" and not principal.is_admin and not principal.department


def _default_home_for_principal(
    principal: DashboardPrincipal, *, prefer_admin: bool = False
) -> str:
    if _awaiting_department(principal):
        return _STAFF_DEPARTMENT_PATH
    if _awaiting_permissions(principal):
        return _STAFF_ACCESS_PATH
    if prefer_admin and principal.is_admin:
        return "/dashboard/admin"
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        return "/dashboard/librarian"
    if principal.is_admin:
        return "/dashboard/admin"
    if principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET):
        return "/dashboard/presets"
    return "/dashboard/staff-feedback"


def _is_path_allowed_for_principal(path: str, principal: DashboardPrincipal) -> bool:
    clean_path = urlsplit(path).path
    if _awaiting_department(principal):
        return clean_path in (_STAFF_DEPARTMENT_PATH, _STAFF_ACCESS_PATH)
    if _awaiting_permissions(principal):
        return clean_path == _STAFF_ACCESS_PATH
    if clean_path in (_STAFF_ACCESS_PATH, _STAFF_DEPARTMENT_PATH) or (principal.source == "roster" and clean_path == "/dashboard/account/password"):
        return False
    if clean_path in ("/dashboard/login", "/dashboard/logout") or clean_path.startswith("/dashboard/login/"):
        return False
    if clean_path == "/dashboard/admin/monitor":
        return principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/admin" or clean_path.startswith("/dashboard/admin/"):
        return principal.is_admin
    if clean_path == "/dashboard/announcements":
        return principal.is_admin
    if clean_path == "/dashboard/staff-feedback" or clean_path.startswith("/dashboard/staff-feedback/"):
        return True
    if clean_path == "/dashboard/eval" or clean_path.startswith("/dashboard/eval/"):
        return principal.is_admin
    if clean_path == "/dashboard/librarian" or clean_path.startswith("/dashboard/librarian/"):
        return principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/flow" or clean_path.startswith("/dashboard/flow/"):
        return principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/presets" or clean_path.startswith("/dashboard/presets/"):
        return principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET)
    if clean_path == "/dashboard/notifications/poll":
        return principal.has_permission(PERM_VIEW_WORKBENCH)
    return True


def _clamp_destination_for_principal(raw_next: str, principal: DashboardPrincipal) -> str:
    default_dest = _default_home_for_principal(principal, prefer_admin=True)
    dest = _safe_next_path(raw_next, default="")
    if not dest or not _is_path_allowed_for_principal(dest, principal):
        return default_dest
    return dest


def _verify_credentials(
    username: str,
    password: str,
    *,
    settings: _DashboardSettings,
    store: SupportStore | None,
) -> VerifiedDashboardCredentials | None:
    clean_user = username.strip()
    if not clean_user or not password:
        return None
    if store is not None:
        db_credentials = store.verify_dashboard_credentials(clean_user, password)
        if db_credentials is not None:
            return db_credentials
        existing = store.get_dashboard_user(clean_user)
        if existing is not None:
            # DB account exists (disabled or wrong password); only allow env bootstrap
            # recovery for the fixed `admin` super-admin if env admin_password matches.
            if clean_user != "admin":
                return None

    env_passwords = {
        "admin": settings.admin_password,
        "librarian": settings.librarian_password,
    }
    expected = env_passwords.get(clean_user, "")
    candidate_bytes = password.encode("utf-8")
    expected_bytes = expected.encode("utf-8") if expected else b"dashboard-disabled"
    if expected and hmac.compare_digest(candidate_bytes, expected_bytes):
        if clean_user == "admin":
            return VerifiedDashboardCredentials(DashboardPrincipal(
                username="admin",
                display_name="超级管理员",
                role="admin",
                permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
                source="env_admin",
            ))
        return VerifiedDashboardCredentials(DashboardPrincipal(
            username="librarian",
            display_name="值班馆员",
            role="librarian",
            permissions=frozenset(DEFAULT_LIBRARIAN_PERMISSIONS),
            source="env_librarian",
        ))
    return None


def _env_session_tag(password: str, raw_token: str) -> str:
    return hmac.new(
        password.encode("utf-8"),
        f"env-session:{raw_token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:24]


def _split_session_cookie(cookie_value: str) -> tuple[str, str]:
    if "." not in cookie_value:
        return cookie_value, ""
    raw_token, env_tag = cookie_value.split(".", 1)
    return raw_token, env_tag


def _principal_from_session(
    request: Request,
    *,
    settings: _DashboardSettings,
    store: SupportStore | None,
) -> DashboardPrincipal | None:
    if store is None:
        return None
    cookie_token = (request.cookies.get(_SESSION_COOKIE_NAME) or "").strip()
    if not cookie_token or len(cookie_token) > 300:
        return None
    raw_token, env_tag = _split_session_cookie(cookie_token)
    if not raw_token:
        return None
    sess = store.get_dashboard_session(raw_token)
    if sess is None:
        return None
    username = str(sess.get("username") or "").strip()
    sess_role = str(sess.get("role") or "").strip()
    if not username:
        return None
    db_user = store.get_dashboard_user(username)
    if db_user is not None:
        if db_user["sso_email"] and not settings.sso_enabled:
            store.delete_dashboard_session(raw_token)
            return None
        if not db_user.get("is_active"):
            if username == "admin" and sess_role == "admin" and settings.admin_password:
                if env_tag and hmac.compare_digest(
                    env_tag, _env_session_tag(settings.admin_password, raw_token)
                ):
                    return DashboardPrincipal(
                        username="admin",
                        display_name="超级管理员",
                        role="admin",
                        permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
                        source="env_admin",
                    )
            store.delete_dashboard_session(raw_token)
            return None
        role = str(db_user.get("role") or "librarian")
        perms = (
            frozenset(ALL_LIBRARIAN_PERMISSIONS)
            if role == "admin"
            else frozenset(normalize_permissions(db_user.get("permissions") or ()))
        )
        return DashboardPrincipal(
            username=username,
            display_name=str(db_user.get("display_name") or username),
            role=role,
            permissions=perms,
            department=str(db_user.get("department") or ""),
            source="roster" if db_user["sso_email"] else "db",
        )
    if username == "admin" and sess_role == "admin" and settings.admin_password:
        if not env_tag or not hmac.compare_digest(
            env_tag, _env_session_tag(settings.admin_password, raw_token)
        ):
            store.delete_dashboard_session(raw_token)
            return None
        return DashboardPrincipal(
            username="admin",
            display_name="超级管理员",
            role="admin",
            permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
            source="env_admin",
        )
    if username == "librarian" and sess_role == "librarian" and settings.librarian_password:
        if not env_tag or not hmac.compare_digest(
            env_tag, _env_session_tag(settings.librarian_password, raw_token)
        ):
            store.delete_dashboard_session(raw_token)
            return None
        return DashboardPrincipal(
            username="librarian",
            display_name="值班馆员",
            role="librarian",
            permissions=frozenset(DEFAULT_LIBRARIAN_PERMISSIONS),
            source="env_librarian",
        )
    return None


def _wants_html_login_redirect(request: Request) -> bool:
    if request.method.upper() != "GET":
        return False
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept


async def _authenticate_principal(
    request: Request,
    settings: _DashboardSettings,
    *,
    rate_limiter: _LoginRateLimiter,
    require_admin: bool = False,
    required_permission: str | None = None,
    any_permissions: tuple[str, ...] = (),
) -> tuple[DashboardPrincipal | None, Response | None]:
    if not settings.enabled:
        return None, _plain_error(404, "not found")
    if require_admin and not settings.admin_password:
        store = _store_from_request(request)
        has_db_admin = bool(
            store is not None
            and any(u.get("role") == "admin" and u.get("is_active") for u in store.list_dashboard_users())
        )
        if not has_db_admin:
            return None, _plain_error(404, "not found")
    if not _secure_public_request(request, settings):
        return None, _plain_error(404, "not found")

    store = _store_from_request(request)
    realm = "Library support administrator" if require_admin else "Library support librarian"
    challenge = f'Basic realm="{realm}", charset="UTF-8"'
    principal: DashboardPrincipal | None = None

    authorization = request.headers.get("authorization", "")
    # Browsers may attach cached Basic credentials only to some paths on the same page.
    if _SESSION_COOKIE_NAME in request.cookies:
        principal = _principal_from_session(request, settings=settings, store=store)
        challenge = ""
    elif authorization:
        scheme, separator, encoded = authorization.partition(" ")
        if scheme.lower() != "basic" or not separator or not encoded or len(encoded) > 4096:
            return None, _plain_error(401, "authentication required", challenge=challenge)
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        username, separator, supplied_password = decoded.partition(":")
        if not separator:
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        client_ip = _client_ip_from_request(request)
        reservation = rate_limiter.reserve_attempt(client_ip=client_ip, username=username)
        if reservation is None:
            retry_after = str(max(1, int(rate_limiter.window_seconds)))
            return None, _plain_error(
                429,
                "too many failed login attempts",
                extra_headers={"Retry-After": retry_after},
            )
        verified = await asyncio.to_thread(
            _verify_credentials,
            username,
            supplied_password,
            settings=settings,
            store=store,
        )
        if verified is None:
            rate_limiter.record_failure(client_ip=client_ip, username=username, reservation=reservation)
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        rate_limiter.record_success(client_ip=client_ip, username=username, reservation=reservation)
        principal = verified.principal

    if principal is None:
        if _wants_html_login_redirect(request):
            target = request.url.path
            if request.url.query:
                target = f"{target}?{request.url.query}"
            login_url = f"/dashboard/login?next={quote(_safe_next_path(target), safe='/')}"
            return None, RedirectResponse(login_url, status_code=303, headers=_SECURITY_HEADERS)
        return None, _plain_error(401, "authentication required", challenge=challenge)

    if _awaiting_department(principal) and request.scope["path"] not in (_STAFF_DEPARTMENT_PATH, _STAFF_ACCESS_PATH):
        return None, _plain_error(403, "department selection required")
    if _awaiting_permissions(principal) and request.scope["path"] not in (_STAFF_ACCESS_PATH, _STAFF_DEPARTMENT_PATH):
        return None, _plain_error(403, "permission denied")
    if principal.source == "roster" and request.scope["path"] == "/dashboard/account/password":
        return None, _plain_error(403, "permission denied")
    if require_admin and not principal.is_admin:
        return None, _plain_error(403, "administrator access required")
    if required_permission and not principal.has_permission(required_permission):
        return None, _plain_error(403, "permission denied")
    if any_permissions and not any(principal.has_permission(p) for p in any_permissions):
        return None, _plain_error(403, "permission denied")
    return principal, None


def _response(body: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> HTMLResponse:
    return HTMLResponse(body, status_code=status_code, headers=headers or _SECURITY_HEADERS)


def _count(value: object) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError, OverflowError):
        return "0"


def _shadow_level_note(pipeline: object) -> str:
    level = getattr(pipeline, "auto_reply_shadow_level", "")
    if level == "full":
        return "全影子：自动回复只保存草稿，不发给读者。馆员仍可手动回复。"
    if level == "templates":
        return "灰度名单内的读者可收到全部自动回复。名单外只自动发送无需追问的固定答案，其他回复保留为草稿。"
    return ""


def _reply_mode(pipeline: object) -> str:
    if not bool(getattr(pipeline, "auto_reply_enabled", False)):
        return "自动回复已关闭；自动回复只记录为影子状态，不调用发送接口（馆员工作台手工回复不受此限制）。"
    if getattr(pipeline, "send_text_fn", None) is None:
        return "自动回复开关已开启，但发送客户端不可用；回复只记录为影子状态。"
    if note := _shadow_level_note(pipeline):
        return note
    if getattr(pipeline, "auto_reply_allowlist", ()) or getattr(pipeline, "gray_enroll_keyword", ""):
        return "灰度发送已开启：允许名单中的读者会收到自动回复，其余为影子记录；馆员在工作台可主动直连回复。"
    return "自动回复已开启且没有白名单门控；符合处理流程的读者可能收到真实回复。"


def _librarian_reply_mode(pipeline: object) -> str:
    if not bool(getattr(pipeline, "auto_reply_enabled", False)):
        return "自动回复暂未开启，系统仅生成参考草稿，不会自动发给读者；您仍可在此直接回复读者。"
    if getattr(pipeline, "send_text_fn", None) is None:
        return "自动回复已开启，但微信发送通道暂不可用，系统暂仅保存参考草稿，请手动回复或前往公众号后台处理。"
    if note := _shadow_level_note(pipeline):
        return note
    if getattr(pipeline, "auto_reply_allowlist", ()) or getattr(pipeline, "gray_enroll_keyword", ""):
        return "当前为试用阶段：仅测试名单内的读者会收到自动回复，其余消息仅生成参考草稿；您可在此直接回复所有读者。"
    return "自动回复已全面开启，常见咨询将由智能客服自动回复，需人工处理的会转入下方待办。"


_NAV_ICONS = {
    "admin": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2" width="5" height="5" rx="1"/>'
        '<rect x="9" y="2" width="5" height="5" rx="1"/>'
        '<rect x="2" y="9" width="5" height="5" rx="1"/>'
        '<rect x="9" y="9" width="5" height="5" rx="1"/>'
        "</svg>"
    ),
    "librarian": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h11a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Z"/>'
        '<path d="M1.5 8.5h3.5l1.2 1.8h3.6L11 8.5h3.5"/>'
        "</svg>"
    ),
    "announcements": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 6.4v3.2a1 1 0 0 0 1 1h1.7l4.8 2.4a.8.8 0 0 0 1.2-.7V3.7a.8.8 0 0 0-1.2-.7L5.2 5.4H3.5a1 1 0 0 0-1 1Z"/>'
        '<path d="M5.2 10.6 6 13.5"/>'
        '<path d="M13 6.2a2.4 2.4 0 0 1 0 3.6"/>'
        "</svg>"
    ),
    "staff_feedback": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.2A1.2 1.2 0 0 1 3.7 2h8.6a1.2 1.2 0 0 1 1.2 1.2v6.6a1.2 1.2 0 0 1-1.2 1.2H6.4L3.2 13.8V11H3.7A1.2 1.2 0 0 1 2.5 9.8V3.2Z"/>'
        '<path d="M5.4 5.5h5.2M5.4 8h3.4"/>'
        "</svg>"
    ),
    "presets": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M3 2.5h7.5L13 5v8.5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-10a1 1 0 0 1 1-1Z"/>'
        '<path d="M5 7.5h6M5 10.5h4"/>'
        "</svg>"
    ),
    "learned_rules": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h5l6 6-4.5 4.5-6-6v-4.5Z"/>'
        '<circle cx="5.5" cy="6.5" r="1"/>'
        "</svg>"
    ),
    "users": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="6.2" cy="5.2" r="2.4"/>'
        '<path d="M2 13.2c.4-2.1 2-3.4 4.2-3.4s3.8 1.3 4.2 3.4"/>'
        '<path d="M11.2 6.8a1.9 1.9 0 1 0 0-3.8"/>'
        '<path d="M11.6 9.8c1.4.2 2.4 1.3 2.7 3.1"/>'
        "</svg>"
    ),
    "eval": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 13h11"/>'
        '<path d="M4.5 10.5V7"/>'
        '<path d="M8 10.5V4"/>'
        '<path d="M11.5 10.5V6"/>'
        '<circle cx="4.5" cy="5.5" r="1"/>'
        '<circle cx="8" cy="2.8" r="1"/>'
        '<circle cx="11.5" cy="4.5" r="1"/>'
        "</svg>"
    ),
    "rag": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.2A1.7 1.7 0 0 1 4.2 1.5H13v12H4.2a1.7 1.7 0 0 0-1.7 1.5V3.2Z"/>'
        '<path d="M2.5 13.5A1.5 1.5 0 0 1 4 12h9"/>'
        '<path d="M5.5 5h5M5.5 8h4"/>'
        "</svg>"
    ),
    "monitor": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<polyline points="1.5 8.5 4.2 8.5 6.1 3.2 9.4 12.8 11.4 8.5 14.5 8.5"/>'
        "</svg>"
    ),
    "flow": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="3" cy="8" r="1.5"/>'
        '<circle cx="13" cy="3.5" r="1.5"/>'
        '<circle cx="13" cy="8" r="1.5"/>'
        '<circle cx="13" cy="12.5" r="1.5"/>'
        '<path d="M4.5 8h7"/>'
        '<path d="M4.5 8c2.4 0 3.2-4.5 7-4.5"/>'
        '<path d="M4.5 8c2.4 0 3.2 4.5 7 4.5"/>'
        "</svg>"
    ),
    "logs": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.2" width="12" height="11.6" rx="1.6"/>'
        '<path d="M4.8 5.8 6.8 7.5 4.8 9.2"/>'
        '<path d="M8.4 9.2h2.8"/>'
        '<path d="M4.8 11.4h6.4"/>'
        "</svg>"
    ),
    "models": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="4.5" y="4.5" width="7" height="7" rx="1.2"/>'
        '<path d="M6.5 2v2.5M9.5 2v2.5M6.5 11.5V14M9.5 11.5V14M2 6.5h2.5M2 9.5h2.5M11.5 6.5H14M11.5 9.5H14"/>'
        "</svg>"
    ),
}

_SIDEBAR_COLLAPSE_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/>'
    '<path d="M6 2.5v11"/>'
    '<path d="M11 6l-2 2 2 2"/>'
    "</svg>"
)
_SIDEBAR_EXPAND_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/>'
    '<path d="M6 2.5v11"/>'
    '<path d="M9 6l2 2-2 2"/>'
    "</svg>"
)
_SIDEBAR_MENU_ICON_SVG = (
    '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" '
    'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
    '<path d="M2.75 4.75h12.5M2.75 9h12.5M2.75 13.25h12.5"/>'
    "</svg>"
)
_SIDEBAR_CLOSE_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
    '<path d="M4 4l8 8M12 4l-8 8"/>'
    "</svg>"
)
_THEME_ICONS = {
    "light": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="8" cy="8" r="3"/>'
        '<path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/>'
        "</svg>"
    ),
    "dark": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M13.2 10.1A5.5 5.5 0 0 1 5.9 2.8a5.6 5.6 0 1 0 7.3 7.3Z"/>'
        "</svg>"
    ),
    "system": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.5" width="12" height="8.5" rx="1.2"/>'
        '<path d="M5.5 13.5h5M8 11v2.5"/>'
        "</svg>"
    ),
}


def _render_theme_switcher(*, theme: str, next_path: str) -> str:
    active = _normalize_theme(theme)
    safe_next = _safe_next_path(next_path, default="/dashboard/librarian")
    options = (
        ("light", "白天", "切换到白天模式"),
        ("dark", "黑夜", "切换到黑夜模式"),
        ("system", "系统", "跟随系统外观"),
    )
    buttons = []
    for value, label, title in options:
        pressed = "true" if active == value else "false"
        buttons.append(
            f'<button class="theme-opt" type="submit" name="theme" value="{value}" '
            f'aria-pressed="{pressed}" title="{title}">'
            f'{_THEME_ICONS[value]}<span>{label}</span></button>'
        )
    return (
        '<form class="theme-switcher" method="post" action="/dashboard/theme" aria-label="外观模式切换">'
        f'<input type="hidden" name="next" value="{escape_html(safe_next)}">'
        f'{"".join(buttons)}'
        "</form>"
    )


def _open_case_counts(
    store: SupportStore | None, principal: DashboardPrincipal | None = None,
) -> dict[str, int]:
    if store is None:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}
    department = (principal.department or "") if principal and not principal.is_admin else None
    try:
        return store.get_open_case_counts(department=department)
    except Exception:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}


def _staff_feedback_badge_count(
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> int:
    if store is None:
        return 0
    try:
        if principal.is_admin:
            counts = store.count_staff_feedback()
            return max(0, int(counts.get("open", 0) or 0))
        counts = store.count_staff_feedback(submitter_username=principal.username)
        return max(0, int(counts.get("unread_reply", 0) or 0))
    except Exception:
        return 0


def _open_case_counts_from_analytics(
    raw_counts: object,
    store: SupportStore | None,
) -> dict[str, int]:
    if isinstance(raw_counts, Mapping):
        total = max(0, int(raw_counts.get("total", 0) or 0))
        emergency = max(0, int(raw_counts.get("emergency", 0) or 0))
        todo = max(0, int(raw_counts.get("staff_todo", max(0, total - emergency)) or 0))
        return {
            "open_count": total,
            "emergency_count": emergency,
            "todo_count": todo,
        }
    return _open_case_counts(store)


def _librarian_announcement_state(
    request: Request,
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> tuple[dict[str, int] | None, bool, bool]:
    """Return (unread_status, auto_open_modal, should_clear_login_cookie) for librarian pages."""
    has_cookie = (request.cookies.get(_LOGIN_ANNOUNCE_COOKIE_NAME) or "").strip() == "1"
    if principal.is_admin or store is None:
        return None, False, has_cookie
    try:
        status = store.get_announcement_unread_status(principal.username)
    except Exception:
        status = {"total": 0, "pinned": 0, "latest_seq": 0, "last_read_seq": 0, "unread_count": 0}
    query_open = request.query_params.get("announcements", "").strip().lower() == "open"
    auto_open = (has_cookie and int(status.get("total", 0) or 0) > 0) or query_open
    return status, auto_open, has_cookie


def _clear_login_announce_cookie(resp: Response) -> Response:
    resp.delete_cookie(
        key=_LOGIN_ANNOUNCE_COOKIE_NAME,
        path="/dashboard/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return resp


def _dashboard_notification_scope(principal: DashboardPrincipal, *, feedback_only: bool = False) -> str:
    department = None if principal.is_admin else (principal.department or "")
    scope = (principal.username, department, feedback_only)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _page_frame(
    *,
    principal: DashboardPrincipal,
    active: str,
    main: str,
    footer: str,
    script: str = "",
    extra_scripts: Sequence[str] = (),
    extra_css: str = "",
    theme: str = "system",
    current_path: str = "/dashboard/librarian",
    open_case_counts: Mapping[str, int] | None = None,
    staff_feedback_badge_count: int = 0,
    announcement_status: Mapping[str, int] | None = None,
    auto_open_announcements: bool = False,
    site_branding: SiteBrandingConfig | None = None,
) -> str:
    nav_items: list[tuple[str, str, str]] = []
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("librarian", "/dashboard/librarian", "馆员工作台"))
    if principal.is_admin:
        nav_items.append(("announcements", "/dashboard/announcements", "公告板"))
        nav_items.append(("staff_feedback", "/dashboard/staff-feedback", "馆员反馈"))
    if principal.is_admin:
        nav_items.append(("admin", "/dashboard/admin", "服务总览"))
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("flow", FLOW_PAGE_PATH, "分流航图"))
    if principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("monitor", "/dashboard/admin/monitor", "服务监控"))
    if principal.is_admin:
        nav_items.append(("logs", "/dashboard/admin/logs", "运行日志"))
    if principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET):
        nav_items.append(("presets", "/dashboard/presets", "模板与词库"))
    if principal.is_admin:
        nav_items.append(("rag", "/dashboard/admin/rag", "知识与规则"))
    if principal.is_admin:
        nav_items.append(("eval", "/dashboard/eval", "评测工作台"))
    if principal.is_admin:
        nav_items.append(("models", "/dashboard/admin/models", "模型配置"))
    if principal.is_admin:
        nav_items.append(("users", "/dashboard/admin/users", "账号权限"))
    if not principal.is_admin:
        nav_items.append(("staff_feedback", "/dashboard/staff-feedback", "问题反馈"))

    can_notify = principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    counts = open_case_counts or {}
    if not principal.is_admin and active != "librarian":
        counts = {}
    open_count = max(0, int(counts.get("open_count", 0) or 0))
    emergency_count = max(0, int(counts.get("emergency_count", 0) or 0))
    sfb_badge = max(0, int(staff_feedback_badge_count or 0))

    links = []
    active_label = footer
    for name, href, label in nav_items:
        current = ' aria-current="page"' if active == name else ""
        if active == name:
            active_label = label
        icon = _NAV_ICONS.get(name, "")
        badge_html = ""
        if name == "librarian" and can_notify:
            badge_cls = "nav-count nav-count--urgent" if emergency_count > 0 else "nav-count"
            hidden_attr = "" if open_count > 0 else " hidden"
            badge_text = "99+" if open_count > 99 else (str(open_count) if open_count > 0 else "")
            badge_html = f'<span class="{badge_cls}" data-notif-open-badge{hidden_attr}>{badge_text}</span>'
        elif name == "staff_feedback":
            hidden_attr = "" if sfb_badge > 0 else " hidden"
            badge_text = "99+" if sfb_badge > 99 else (str(sfb_badge) if sfb_badge > 0 else "")
            badge_html = f'<span class="nav-count" data-notif-staff-feedback-badge{hidden_attr}>{badge_text}</span>'
        links.append(f'<a href="{href}"{current}>{icon}<span>{label}</span>{badge_html}</a>')
    navigation = "".join(links)
    home_href = _default_home_for_principal(principal)
    can_chat = principal.has_permission(PERM_VIEW_WORKBENCH)
    style_tag = _inline_css_tag(extra_css=extra_css + CHAT_CSS if can_chat else extra_css)
    font_preload = _font_preload_tag()
    font_preload_line = f"\n  {font_preload}" if font_preload else ""
    script_parts = [
        f"<script>{_THEME_SWITCH_SCRIPT}</script>",
        f"<script>{_SOFT_NAV_SCRIPT}</script>",
        f"<script>{NOTICE_TOAST_SCRIPT}</script>",
    ]
    if can_chat:
        script_parts.append(f"<script>{CHAT_SCRIPT}</script>")
    show_notifications = can_notify or active == "staff_feedback"
    if show_notifications:
        script_parts.append(f"<script>{NOTIFICATION_SCRIPT}</script>")
    has_librarian_ann = not principal.is_admin
    if has_librarian_ann:
        ann_map = announcement_status or {}
        ann_trigger_html = render_librarian_announcement_trigger(
            unread_count=max(0, int(ann_map.get("unread_count", 0) or 0)),
            total_count=max(0, int(ann_map.get("total", 0) or 0)),
            latest_seq=max(0, int(ann_map.get("latest_seq", 0) or 0)),
            auto_open=auto_open_announcements,
            username=principal.username,
        )
        script_parts.append(f"<script>{ANNOUNCEMENT_MODAL_SCRIPT}</script>")
    else:
        ann_trigger_html = ""
    workspace_cls = "workspace workspace--has-ann" if has_librarian_ann else "workspace"
    if script:
        script_parts.append(f"<script>{script}</script>")
    for extra_script in extra_scripts:
        if extra_script:
            script_parts.append(f"<script>{extra_script}</script>")
    script_tag = "".join(script_parts)
    notif_control_html = (
        render_notification_sidebar_control(
            open_count=open_count, emergency_count=emergency_count, feedback_only=not can_notify,
            notification_scope=_dashboard_notification_scope(principal, feedback_only=not can_notify),
            feedback_scope=hashlib.sha256(principal.username.encode()).hexdigest()[:16],
        )
        if show_notifications
        else ""
    )
    notif_toasts_html = render_notification_toast_region()
    user_label = principal.display_name or principal.username
    avatar_char = (user_label or "馆")[:1].upper()
    role_text = "管理员" if principal.is_admin else "馆员"
    safe_theme = _normalize_theme(theme)
    theme_meta = _theme_meta_tags(safe_theme)
    brand_logo_sidebar = _render_brand_logo(32)
    brand_logo_mobile = _render_brand_logo(26)
    theme_switcher = _render_theme_switcher(theme=safe_theme, next_path=current_path)
    account_current = ' aria-current="page"' if active == "account" else ""
    password_link = "" if principal.source == "roster" else (
        f'<a class="nav-account-link" href="/dashboard/account/password"{account_current} title="修改登录密码">修改密码</a>'
    )
    branding = site_branding if site_branding is not None else PolicyCatalog.default().site_branding
    site_name = str(getattr(branding, "site_name", "") or "").strip() or "图书馆智能客服"
    org_name = str(getattr(branding, "organization_name", "") or "").strip() or "汕头大学图书馆"
    footer_brand = str(getattr(branding, "footer_brand", "") or "").strip() or "汕头大学图书馆智能客服"
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="{safe_theme}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{theme_meta}
  <meta name="referrer" content="strict-origin">{font_preload_line}
  <title>{escape_html(site_name)} · {escape_html(footer)}</title>
  <link rel="icon" type="image/png" href="{_FAVICON_DATA_URI}">
  {style_tag}
</head>
<body>
  <a class="skip-link" href="#main-content">跳到主要内容</a>
  <div class="shell">
    <input type="checkbox" id="sidebar-toggle" class="sidebar-toggle-input" aria-label="切换侧边栏">
    <label for="sidebar-toggle" class="sidebar-backdrop" aria-hidden="true"></label>
    <aside class="sidebar masthead" aria-label="主导航">
      <div class="sidebar-top">
        <div class="sidebar-brand-row">
          <a class="brand" href="{home_href}" aria-label="{escape_html(site_name)}，工作台">
            {brand_logo_sidebar}
            <span class="brand-copy">
              <span class="brand-name">{escape_html(site_name)}</span>
              <span class="brand-sub">{escape_html(org_name)}</span>
            </span>
          </a>
          <label for="sidebar-toggle" class="sidebar-collapse-btn" title="收起侧边栏" aria-label="收起侧边栏">
            <span class="sidebar-icon-desktop" aria-hidden="true">{_SIDEBAR_COLLAPSE_ICON_SVG}</span>
            <span class="sidebar-icon-mobile" aria-hidden="true">{_SIDEBAR_CLOSE_ICON_SVG}</span>
          </label>
        </div>
        <nav class="role-switch" aria-label="工作视图">{navigation}</nav>
      </div>
      <div class="masthead-right sidebar-footer">
        {notif_control_html}
        {theme_switcher}
        <div class="nav-user">
          <div class="nav-user-top">
            <span class="nav-avatar" aria-hidden="true">{escape_html(avatar_char)}</span>
            <div class="nav-user-meta">
              <span class="nav-user-name" title="{escape_html(principal.username)}">{escape_html(user_label)}</span>
              <span class="nav-user-role">{role_text}</span>
            </div>
          </div>
          <div class="nav-user-actions">
            {password_link}
            <form method="post" action="/dashboard/logout">
              <button class="nav-logout" type="submit" title="退出登录">退出登录</button>
            </form>
          </div>
        </div>
      </div>
    </aside>
    <div class="{workspace_cls}">
      <header class="workspace-topbar">
        <div class="workspace-topbar-inner">
          <label for="sidebar-toggle" class="sidebar-open-btn" title="展开侧边栏" aria-label="展开侧边栏">
            <span class="sidebar-icon-desktop" aria-hidden="true">{_SIDEBAR_EXPAND_ICON_SVG}</span>
            <span class="sidebar-icon-mobile" aria-hidden="true">{_SIDEBAR_MENU_ICON_SVG}</span>
            <span class="sidebar-open-label">展开侧边栏</span>
          </label>
          <a class="mobile-brand" href="{home_href}" aria-label="{escape_html(site_name)}，工作台">
            {brand_logo_mobile}
            <span class="brand-name">{escape_html(site_name)}</span>
          </a>
          <span class="mobile-page-label">{escape_html(active_label)}</span>
          {ann_trigger_html}
        </div>
      </header>
      <main id="main-content">{main}</main>
      <footer class="footer"><span>{escape_html(footer)}</span><span>{escape_html(footer_brand)}</span></footer>
    </div>
  </div>
  {CHAT_DIALOG if can_chat else ""}
  {notif_toasts_html}
  {script_tag}
</body>
</html>"""


def _compact_page_head(
    *,
    title: str,
    subtitle: str = "",
    tag: str = "",
    snapshot: str = "",
    extra_meta_html: str = "",
) -> str:
    sub_html = f'<span class="updated-at">{escape_html(subtitle)}</span>' if subtitle else ""
    tag_html = f'<span class="demo-tag">{escape_html(tag)}</span>' if tag else ""
    snap_html = f'<span class="updated-at">更新于 {escape_html(snapshot)}</span>' if snapshot else ""
    meta_inner = f"{tag_html}{snap_html}{extra_meta_html}"
    meta_html = f'<div class="page-meta">{meta_inner}</div>' if meta_inner else ""
    return (
        '<section class="page-head page-head--compact" aria-labelledby="page-title">'
        '<div class="page-title-group">'
        f'<h1 id="page-title" tabindex="-1">{escape_html(title)}</h1>'
        f"{sub_html}"
        "</div>"
        f"{meta_html}"
        "</section>"
    )


_ALLOWLIST_SOURCE_LABELS = {
    "keyword": "关键词入组",
    "admin": "管理员添加",
}


def _dynamic_allowlist_rows(entries: list[dict[str, object]]) -> str:
    rows: list[str] = []
    for entry in entries:
        account_id = str(entry.get("account_id", ""))
        reader_id = str(entry.get("reader_id", ""))
        raw_source = str(entry.get("source", ""))
        source = _ALLOWLIST_SOURCE_LABELS.get(raw_source, raw_source)
        updated_raw = str(entry.get("updated_at_utc", ""))
        updated_short = format_utc8_short(updated_raw)
        updated_html = (
            f'<time datetime="{escape_html(updated_raw)}" title="{escape_html(updated_raw)}">{escape_html(updated_short)}</time>'
            if updated_raw
            else ""
        )
        item_value = f"{account_id}\t{reader_id}"
        rows.append(
            "<tr>"
            '<td class="allowlist-cell-check"><input class="allowlist-check" type="checkbox" form="allowlist-batch-form" '
            f'name="item" value="{escape_html(item_value)}" aria-label="选择 {escape_html(reader_id)}"></td>'
            f'<td data-label="账户 ID"><code>{escape_html(account_id)}</code></td>'
            f'<td class="allowlist-reader" data-label="读者 OpenID"><code>{escape_html(reader_id)}</code></td>'
            f'<td data-label="来源">{escape_html(source)}</td>'
            f'<td data-label="最近更新">{updated_html}</td>'
            '<td class="allowlist-cell-action"><details class="trash-confirm">'
            f'<summary class="icon-btn icon-btn--danger" aria-label="移出 {escape_html(reader_id)}" title="移出">'
            f"{_TRASH_ICON_SVG}</summary>"
            '<form class="trash-confirm-popover" method="post" action="/dashboard/admin/allowlist/remove">'
            f'<input type="hidden" name="account_id" value="{escape_html(account_id)}">'
            f'<input type="hidden" name="reader_id" value="{escape_html(reader_id)}">'
            '<input type="hidden" name="confirm" value="yes">'
            '<span class="trash-confirm-label">确认移出？</span>'
            '<button class="button button--danger button--xs" type="submit">确认</button>'
            "</form></details></td></tr>"
        )
    return "".join(rows) or '<tr><td colspan="6">动态名单暂无条目。</td></tr>'


def _admin_allowlist_panel(store: SupportStore, pipeline: object, metrics: dict[str, object]) -> str:
    entries = store.list_allowlist(limit=200)
    dynamic_total = int(metrics.get("dynamic_allowlist_count", 0))
    static_total = len(store.active_static_readers(getattr(pipeline, "auto_reply_allowlist", frozenset())))
    batch_form = ""
    batch_controls = ""
    if entries:
        batch_form = (
            '<form id="allowlist-batch-form" method="post" action="/dashboard/admin/allowlist/remove-batch">'
            '<input type="hidden" name="confirm" value="yes">'
            "</form>"
        )
        batch_controls = (
            '<div class="allowlist-batch-actions">'
            '<details class="batch-confirm" id="batch-remove-details">'
            '<summary class="button button--danger-quiet">删除已选<span id="selected-count"></span></summary>'
            '<span class="trash-confirm-popover">'
            '<span class="trash-confirm-label">确认删除选中条目？</span>'
            '<button class="button button--danger button--xs" type="submit" form="allowlist-batch-form">确认删除</button>'
            "</span>"
            "</details>"
            "</div>"
        )
    table = (
        '<div class="table-wrap"><table class="data-table allowlist-table">'
        '<caption class="sr-only">动态自动回复允许名单</caption>'
        "<thead><tr>"
        '<th scope="col"><label class="allowlist-select-wrap">'
        '<input type="checkbox" id="allowlist-select-all" aria-label="全选动态条目">'
        '<span class="allowlist-select-label">全选</span></label></th>'
        '<th scope="col">账户 ID</th><th scope="col">读者 OpenID</th>'
        '<th scope="col">来源</th><th scope="col">最近更新</th><th scope="col">操作</th>'
        "</tr></thead>"
        f"<tbody>{_dynamic_allowlist_rows(entries)}</tbody></table></div>"
    )
    add = action_dialog(
        "allowlist-add", "添加读者",
        '<form class="allowlist-add-form" method="post" action="/dashboard/admin/allowlist/add">'
        '<label>账户 ID<input class="form-control" name="account_id" value="default" maxlength="255" required autocomplete="off"></label>'
        '<label>读者 OpenID<input class="form-control" name="reader_id" maxlength="255" required autocomplete="off"></label>'
        '<button class="button" type="submit">加入名单</button>'
        "</form>",
    )
    return (
        '<div class="dashboard-grid"><section class="panel panel--allowlist" aria-labelledby="allowlist-title">'
        '<div class="panel-head">'
        '<h2 id="allowlist-title">自动回复白名单</h2>'
        f'<span class="period-chip">动态 {_count(dynamic_total)} · 静态 {_count(static_total)}</span>'
        "</div>"
        f'{batch_form}<div class="allowlist-toolbar">'
        '<h3 class="subsection-title">动态名单条目</h3>'
        f"{add}{batch_controls}</div>{table}"
        "</section></div>"
    )


def _admin_history_maintenance_panel(store: SupportStore) -> str:
    pending_clear_epoch = store.history_clear_cleanup_epoch()
    cleanup_retry = (
        '<div class="history-clear-retry"><p role="status">历史已清空；旧图片或中继日志仍在隔离区，可安全重试清理。</p>'
        '<form method="post" action="/dashboard/admin/history/clear">'
        '<input type="hidden" name="cleanup_epoch" value="'
        f'{pending_clear_epoch}'
        '"><button class="button" type="submit">仅清理上次残留</button></form></div>'
        if pending_clear_epoch is not None else ""
    )
    counts = store.history_table_counts()
    inbound_n = counts.get("inbound_events", 0)
    cases_n = counts.get("staff_cases", 0)
    feedback_n = counts.get("feedback_records", 0)
    triage_n = counts.get("triage_runs", 0)
    phrase_escaped = escape_html(CLEAR_HISTORY_CONFIRM_PHRASE)
    backup = action_dialog(
        "history-backup", "备份历史数据",
        '<p class="panel-note">备份包含完整 SQLite 数据库、中继事件日志与计数清单（ZIP，仅管理员可下载）。</p>'
        '<form class="history-backup-form" method="post" action="/dashboard/admin/history/backup" '
        'data-download-submit="1" data-pending-immediate="1" '
        'data-pending-title="正在打包历史数据备份" '
        'data-pending-desc="正在在线热备份 SQLite 数据库与所选附件为 ZIP 压缩包，完成后将自动开始下载，请稍候…">'
        '<div class="history-backup-checks">'
        '<label class="confirm-label"><input type="checkbox" name="include_media" value="yes"> 同时打包读者咨询图片（不含馆员反馈附件，超出 64 MB 恢复上限的图片将略过）</label>'
        '<label class="confirm-label"><input type="checkbox" name="include_assets" value="yes"> 同时打包知识、规则与评测题库资产（0./1./9./模板/过滤/提示词/策略/评测题库）</label>'
        "</div>"
        '<button class="button" type="submit">下载历史备份</button>'
        "</form>",
    )
    restore = action_dialog(
        "history-restore-details", "从备份导入恢复",
        '<div class="history-restore-box">'
        '<p class="history-restore-title">导入历史数据备份（支持 ZIP 备份包或 SQLite 文件）</p>'
        '<p class="panel-note">上传历史备份 <code>.zip</code> 或单个 <code>.sqlite</code> 文件（上限 64 MB）。恢复会覆盖对话与分流历史，未包含的咨询图片将不再可用。只有包含中继日志的备份才会替换现有中继日志。账号、当前登录会话、运行日志与探活历史始终保留。未完成批次会自动归档，不会向读者重复发信。</p>'
        '<form class="history-restore-form" id="history-restore-form" method="post" '
        'action="/dashboard/admin/history/restore" enctype="multipart/form-data" '
        'data-pending-immediate="1" data-pending-title="正在导入并恢复历史备份" '
        'data-pending-desc="正在校验备份文件完整性并在单事务内恢复历史数据，期间请勿刷新或关闭页面…">'
        '<label class="history-file-field">选择备份文件（.zip / .sqlite）'
        '<input class="form-control" type="file" id="history-restore-file" name="backup_file" accept=".zip,.sqlite,.db" required>'
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" name="include_config" value="yes">'
        " 同时恢复自动回复白名单及退出记录、模板草稿、内置模板修改、自学习词库、公告和已读状态（不覆盖账号与当前登录会话）"
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" name="restore_assets" value="yes">'
        " 若备份含知识、规则或评测题库资产，同步还原并热重载"
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" id="history-restore-check" name="confirm" value="yes" required>'
        " 我确认使用所选备份文件覆盖当前历史记录"
        "</label>"
        '<div class="history-restore-actions">'
        '<button class="button" type="submit">导入并恢复备份</button>'
        "</div>"
        "</form>"
        "</div>"
    )
    clear = action_dialog(
        "history-clear-details", "清空历史记录",
        '<div class="history-clear-box">'
        '<p class="history-clear-title">不可逆危险操作：一键清空全部历史记录</p>'
        '<ul class="history-clear-scope">'
        "<li><strong>将永久删除</strong>：全部入站私信、合批队列、分诊审计与纠偏标注、馆员工单与回复对话、出站回复记录、读者意见反馈、澄清上下文、按日入站统计及中继事件日志。</li>"
        "<li><strong>将完整保留</strong>：账号与登录会话、自动回复白名单、标准模板与自学习词库、RAG 知识库文档、模型配置、运行日志与服务探活历史。</li>"
        "</ul>"
        '<p class="panel-note">操作不可恢复，建议先备份历史数据或导出意见反馈留档。</p>'
        '<form class="history-clear-form" id="history-clear-form" method="post" action="/dashboard/admin/history/clear" '
        'data-pending-immediate="1" data-pending-title="正在清空历史记录" '
        'data-pending-desc="正在永久清空业务对话与分流历史记录，请稍候…">'
        '<label class="confirm-label">'
        '<input type="checkbox" id="history-clear-check" name="confirm" value="yes" required>'
        " 我已了解并备份必要数据，确认立即清空上述全部历史记录"
        "</label>"
        '<div class="history-phrase-field">'
        '<label for="history-clear-phrase">请输入以下确认语句以解锁删除按钮：'
        f'<code class="history-confirm-phrase">{phrase_escaped}</code>'
        "</label>"
        f'<input class="form-control" id="history-clear-phrase" name="confirm_phrase" '
        f'data-expected="{phrase_escaped}" placeholder="请完整输入上方确认语句" '
        'required autocomplete="off" spellcheck="false">'
        "</div>"
        '<div class="history-clear-submit-row">'
        '<button class="button button--danger" id="history-clear-submit" type="submit" disabled>永久清空全部历史记录</button>'
        '<span class="history-clear-hint" id="history-clear-hint" aria-live="polite">请先勾选确认项并完整输入确认语句</span>'
        "</div>"
        "</form></div>", danger=True,
    )
    return (
        '<div class="dashboard-grid">'
        '<section id="history-maintenance" class="panel panel--span-12 history-maint-panel" '
        'aria-labelledby="history-maintenance-title">'
        '<div class="panel-head">'
        '<h2 id="history-maintenance-title">历史数据维护</h2>'
        f'<span class="period-chip">消息 {_count(inbound_n)} · 工单 {_count(cases_n)} · 反馈 {_count(feedback_n)} · 分诊 {_count(triage_n)}</span>'
        '</div><div class="history-maint-actions">'
        f'{backup}{restore}'
        '<a class="button button--quiet" href="/dashboard/feedback/export?format=md" download>导出意见反馈 (.md)</a>'
        '<a class="button button--quiet" href="/dashboard/feedback/export?format=csv" download>导出反馈表格 (.csv)</a>'
        f"{cleanup_retry}{clear}</div></section></div>"
    )


def _sanitize_csv_cell(value: str) -> str:
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _format_feedback_export(
    items: Sequence[Mapping[str, Any]],
    *,
    fmt: str,
    now_epoch: float,
    operator: str,
    truncated: bool,
) -> tuple[bytes, str]:
    exported_utc8 = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y-%m-%d %H:%M:%S")
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["反馈编号", "提交时间(UTC+8)", "状态", "反馈内容", "馆员备注"])
        for item in items:
            raw_status = str(item.get("status") or "recorded").strip().lower()
            status_label = _FEEDBACK_EXPORT_STATUS_LABELS.get(raw_status, raw_status or "已记录")
            writer.writerow(
                [
                    str(item.get("feedback_id", "")),
                    str(item.get("created_at_utc8", "")),
                    status_label,
                    _sanitize_csv_cell(str(item.get("content", ""))),
                    _sanitize_csv_cell(str(item.get("staff_note", ""))),
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8"

    lines = [
        "# 图书馆智能客服 · 读者意见反馈文档",
        "",
        f"- **导出时间**：{exported_utc8} (UTC+8)",
        f"- **导出人**：{operator or 'staff'}",
        f"- **反馈条数**：{len(items)} 条",
        "- **隐私说明**：只省略单独存储的读者标识和账号标识。"
        "反馈正文和馆员备注可能含个人信息，分享前请人工核对。",
    ]
    if truncated:
        lines.append(
            f"- **导出已截断**：超出每次 {DEFAULT_FEEDBACK_EXPORT_LIMIT} 条上限，"
            f"仅导出最新 {len(items)} 条，更早的记录未导出。"
        )
    lines.append("")
    if not items:
        lines.append("当前暂无读者意见反馈记录。")
        lines.append("")
    else:
        for idx, item in enumerate(items, start=1):
            fid = item.get("feedback_id", "")
            ts = str(item.get("created_at_utc8") or "").strip() or "未知时间"
            raw_status = str(item.get("status") or "recorded").strip().lower()
            status_label = _FEEDBACK_EXPORT_STATUS_LABELS.get(raw_status, raw_status or "已记录")
            content = str(item.get("content") or "").strip() or "（空内容）"
            staff_note = str(item.get("staff_note") or "").strip()
            lines.append(f"## {idx}. 反馈 #{fid}（{ts} · {status_label}）")
            lines.append("")
            for content_line in content.splitlines() or ["（空内容）"]:
                lines.append(f"> {content_line}")
            lines.append("")
            if staff_note:
                lines.append(f"- **馆员备注**：{staff_note}")
                lines.append("")
    return "\n".join(lines).encode("utf-8"), "text/markdown; charset=utf-8"


def _filter_supported_kwargs(fn: Any, candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Return subset of `candidates` accepted by `fn` for cross-wave compatibility."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {k: v for k, v in candidates.items() if v is not None}
    return {k: v for k, v in candidates.items() if k in params and v is not None}


_ADMIN_RESULT_NOTICES = {
    "added": "已加入动态名单。",
    "existing": "条目已存在，已更新来源。",
    "removed": "已移出动态名单。",
    "batch-removed": "已批量移出选中的动态名单条目。",
    "triage-saved": "分诊纠偏标注已保存（可用于后续离线评测与路由调优）。",
    "triage-to-feedback": "已转入「意见反馈看板」并同步保存纠偏标注。",
    "triage-already-feedback": "该记录已关联反馈看板，已同步更新纠偏标注。",
    "triage-to-staff": "已补建人工待办工单并同步保存纠偏标注。",
    "triage-already-staff": "该记录已关联人工工单，已同步更新纠偏标注。",
    "triage-rule-learned": "已通过安全护栏并激活为快捷触发词（立即热生效），同时已保存纠偏标注。",
    "triage-rule-conflict": "沉淀失败：该触发词已指向其他模板或路由。",
    "triage-learn-blocked": "未通过安全护栏，无法沉淀为快捷触发词。",
    "not-found": "没有找到该记录。",
    "invalid": "操作未执行，请先勾选条目或检查输入。",
    "history-clear-invalid": "清空未执行：请勾选二次确认并完整输入指定的确认语句。",
    "history-clear-failed": "清空历史记录前置操作失败，请检查运行日志后重试。",
    "history-clear-stale": "清理重试已过期，没有删除任何新历史或媒体。",
    "history-restore-invalid": "导入未执行：请选择备份文件并勾选确认覆盖项。",
    "history-restore-too-large": "导入失败：备份文件或回滚所需的在线数据超出上限（上传上限 64 MB，数据库上限 256 MB）。",
    "history-restore-corrupt": "导入失败：备份文件格式无效、损坏或数据结构不兼容，现有数据未受影响。",
    "history-restore-failed": "导入备份时发生异常，现有数据已回滚保留，请检查运行日志。",
    "history-restore-media-pending": "数据库恢复已完成，但部分图片仍在内部暂存。已发布图片可用，暂存图片仍可读取，并会在下次启动重试。",
}
_ADMIN_ERROR_RESULTS = frozenset(
    {
        "invalid",
        "not-found",
        "triage-rule-conflict",
        "triage-learn-blocked",
        "history-clear-invalid",
        "history-clear-failed",
        "history-clear-stale",
        "history-restore-invalid",
        "history-restore-too-large",
        "history-restore-corrupt",
        "history-restore-failed",
    }
)
_LEARN_BLOCK_REASON_MESSAGES = {
    "too_long": "超过 18 字长句不适合沉淀为精确触发词，请先保存纠偏标注并在「评测工作台」转为评测用例。",
    "too_short": "触发词过短（至少 2 个字符），容易误杀正常消息。",
    "multiline_text": "触发词不支持多行文本。",
    "contains_url": "含链接文本不允许沉淀为快捷触发词。",
    "contains_book_title": "含书名号《》的个案提问不允许沉淀为快捷触发词。",
    "contains_email": "含邮箱的隐私文本不允许沉淀为快捷触发词。",
    "contains_long_digits": "含连续数字（疑似学号/手机号）的文本不允许沉淀为快捷触发词。",
    "personal_or_case_specific": "含个人/个案措辞的文本不允许沉淀为快捷触发词。",
    "safety_keyword_blocked": "含安全/急救关键词，受安全护栏拦截。",
    "incident_or_error_blocked": "含报错或投诉词，不允许沉淀为非抱怨类的快捷触发词。",
    "conflicts_gray_enroll": "与灰度入组口令冲突。",
    "already_in_static_greetings": "该短语已在内置问候词表中，无需重复沉淀。",
    "already_in_static_invalids": "该短语已在内置噪音/致谢词表中，无需重复沉淀。",
    "already_in_preset_aliases": "该短语已在目标 1.* 模板别名中，无需重复沉淀。",
    "conflicts_existing_preset_alias": "该短语已被其他 1.* 模板别名占用。",
}


def _admin_notice_from_params(result: str, query_params: Mapping[str, str] | None = None) -> tuple[str, str]:
    clean = str(result or "").strip()
    if clean == "history-clear-cleanup-pending":
        return (
            "历史已清空，但旧媒体或中继日志仍在隔离区；请使用管理员面板的专用按钮，仅重试旧文件清理。",
            "warn",
        )
    if clean == "history-clear-cleanup-done":
        return "已安全清理上次清空残留；期间新增消息和媒体保持不变。", "success"
    if clean == "history-cleared":
        deleted = _parse_non_negative_notice_int(query_params.get("deleted") if query_params else None, default=0)
        relay_n = _parse_non_negative_notice_int(query_params.get("relay") if query_params else None, default=0)
        relay_part = f"、中继日志 {relay_n:,} 条" if relay_n > 0 else ""
        return (
            f"已永久清空全部对话与分流历史记录（删除数据库记录 {deleted:,} 条{relay_part}）；账号、白名单、模板与词库、RAG 及模型配置均已保留。",
            "info",
        )
    if clean == "history-restore-media-pending":
        restored = _parse_non_negative_notice_int(query_params.get("restored") if query_params else None, default=0)
        media_n = _parse_non_negative_notice_int(query_params.get("media") if query_params else None, default=0)
        pending_n = _parse_non_negative_notice_int(query_params.get("media_pending") if query_params else None, default=0)
        return (
            f"数据库恢复已完成（恢复 {restored:,} 行）；本地图片已发布 {media_n:,} 张，仍有 {pending_n:,} 张在内部暂存且可读取，下次启动会重试。",
            "warn",
        )
    if clean == "history-restored":
        restored = _parse_non_negative_notice_int(query_params.get("restored") if query_params else None, default=0)
        relay_n = _parse_non_negative_notice_int(query_params.get("relay") if query_params else None, default=0)
        media_n = _parse_non_negative_notice_int(query_params.get("media") if query_params else None, default=0)
        assets_n = _parse_non_negative_notice_int(query_params.get("assets") if query_params else None, default=0)
        relay_part = f"、中继日志 {relay_n:,} 条" if relay_n > 0 else ""
        media_part = f"、本地图片 {media_n:,} 张" if media_n > 0 else ""
        assets_part = f"、Markdown 资产 {assets_n:,} 个" if assets_n > 0 else ""
        return (
            f"已从备份成功导入历史数据（恢复数据库记录 {restored:,} 条{relay_part}{media_part}{assets_part}），账号与当前登录会话保持不变。",
            "info",
        )
    if clean == "triage-learn-blocked":
        reason_code = str(query_params.get("reason") if query_params else "").strip()
        detail = _LEARN_BLOCK_REASON_MESSAGES.get(reason_code, "")
        if detail:
            return f"未通过安全护栏：{detail}", "error"
    text = _ADMIN_RESULT_NOTICES.get(clean, "")
    if not text:
        return "", "info"
    return text, ("error" if clean in _ADMIN_ERROR_RESULTS else "info")
_VALID_TRIAGE_FEEDBACK_ROUTES = frozenset(
    {
        "tier1_preset",
        "tier2_rag",
        "staff_action",
        "feedback",
        "vague_complaint",
        "greeting",
        "unknown",
        "corpus_gap",
        "false_alarm",
        "ok",
    }
)
_USER_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("馆员账号已创建。", "info"),
    "updated": ("账号权限与状态已保存。", "info"),
    "deleted": ("账号已删除，历史记录保留，用户名不可重用。", "info"),
    "pw-updated": ("密码已重置，旧会话已全部失效。", "info"),
    "not-found": ("未找到该账号。", "error"),
    "invalid": ("操作未执行，请检查用户名（2–32位字母数字下划线）和密码（至少 6 位）。", "error"),
    "duplicate": ("该用户名已存在。", "error"),
    "invalid-name": ("请填写馆员姓名，最多 64 个字符。", "error"),
    "sso-invalid": ("汕大账号格式有误或已绑定其他账号。请核对账号，不要填写邮箱后缀。", "error"),
    "reserved": ("admin 与 librarian 为系统保留内置账号名，请使用其他用户名。", "error"),
    "self-protected": ("不能删除、停用当前登录的管理员账号或取消自身的管理员角色。", "error"),
    "last-admin": ("未配置环境变量管理员密码时，不能删除、停用或降级最后一个启用的管理员账号。", "error"),
}
_ACCOUNT_PASSWORD_NOTICES: dict[str, tuple[str, str]] = {
    "wrong-current": ("当前密码不正确，请重新输入。", "error"),
    "mismatch": ("两次输入的新密码不一致，请核对后重试。", "error"),
    "same": ("新密码不能与当前密码相同。", "error"),
    "invalid": ("新密码格式无效，请填写至少 6 位、不能全为空格且长度适中的密码。", "error"),
    "env-managed": ("当前为系统内置账号，无法在网页端直接修改密码，请联系管理员处理。", "error"),
    "rate-limited": ("当前密码校验失败次数过多，请 5 分钟后再试。", "error"),
    "not-found": ("未找到当前账号或该账号已被停用。", "error"),
}
_LIBRARIAN_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "closed": ("工单已标记结案。", "info"),
    "ignored": ("工单已忽略，已移出待办队列（可在「全部工单」中查看或恢复）。", "info"),
    "restored": ("工单已恢复为待跟进状态。", "info"),
    "transferred": ("工单已转派，原处理状态保持不变。", "info"),
    "inbox-ignored": ("私信已标记忽略（无需回复）。", "info"),
    "ignore-stale": ("未忽略。工单或留言已更新，请查看最新消息后重新确认。", "error"),
    "restore-stale": ("未撤销忽略。请核对最新工单状态后再操作。", "error"),
    "inbox-restored": ("已撤销忽略。", "info"),
    "inbox-to-feedback": ("已转入「意见反馈看板」。", "info"),
    "inbox-to-feedback-sent": ("已转入「意见反馈看板」并向读者补发反馈回执。", "info"),
    "inbox-already-feedback": ("该条私信已登记在「意见反馈看板」中。", "info"),
    "inbox-feedback-receipt-failed": ("已转入「意见反馈看板」，但补发回执失败（可能已超 48 小时或 5 条回复上限）。", "error"),
    "inbox-to-staff": ("已为该条私信创建人工待办工单。", "info"),
    "inbox-already-staff": ("该条私信已关联人工工单（若原工单已忽略则已恢复）。", "info"),
    "replied": ("微信回复已发送。", "info"),
    "replied-campus-pending": ("微信回复已发送，工单仍待校区确认。", "info"),
    "reply-stale": ("回复未发送。请刷新页面，核对读者的最新留言后再发送。", "error"),
    "reply-sent-followup": ("微信回复已发送；读者有新消息，工单仍待跟进。", "info"),
    "reply-sent-closed": ("微信回复已发送，工单仍为「已结案」。", "info"),
    "shadow-sent": ("已将智能客服的参考回复通过微信发送给读者。", "info"),
    "shadow-already-sent": ("该条参考回复已发送给读者，无需重复发送。", "info"),
    "shadow-stale": ("这条参考回复已过时，请查看会话后再回复。", "error"),
    "draft-created": ("已生成常用模板草稿，请前往「模板与词库」查看审核。", "info"),
    "quota-blocked": ("已超过微信 48 小时回复时限或已达 5 条回复上限，无法在此直接发送，请前往微信公众号后台回复。", "error"),
    "quota-insufficient": ("本次回复所需条数超过当前剩余回复额度，请减少图片数量或分开发送。", "error"),
    "too-many-images": ("单次最多同时发送 5 张图片，请减少图片数量后重试。", "error"),
    "image-invalid": ("图片格式不支持，请上传 PNG、JPG 或 GIF 图片。", "error"),
    "image-too-large": ("图片文件超过 10MB 上限，请压缩后再试。", "error"),
    "partial-sent": ("部分回复已发送给读者，其余图片发送失败，请稍后单独补发。", "error"),
    "send-failed": ("微信消息发送失败（工单状态未变更），请稍后重试或前往微信公众号后台回复。", "error"),
    "send-unknown": ("发送结果未确认，请核对微信记录和工单，避免重复发送。", "error"),
    "not-found": ("未找到对应工单或私信，或状态已变更。", "error"),
    "invalid": ("操作未执行，请检查回复内容（单条最多约 600 字且不能为空）或确认已勾选。", "error"),
}
_LIBRARIAN_REPLY_JSON_STATUS_MAP: dict[str, int] = {
    "replied": 200,
    "replied-campus-pending": 200,
    "reply-stale": 409,
    "reply-sent-followup": 200,
    "reply-sent-closed": 200,
    "invalid": 400,
    "image-invalid": 400,
    "too-many-images": 400,
    "not-found": 404,
    "quota-blocked": 409,
    "quota-insufficient": 409,
    "image-too-large": 413,
    "send-failed": 502,
    "send-unknown": 502,
    "partial-sent": 502,
}
_PRESET_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "saved": ("模板草稿已保存（修改后需重新通过 AI 终审方可发布）。", "info"),
    "published": ("已通过校验与智能复核！常用模板已保存并立即生效。", "info"),
    "ai-rejected": ("发布被驳回：未通过双审校验，请根据审核意见修改正文或补充「修改补充说明」后重试。", "error"),
    "rejected": ("已将该模板草稿标记为驳回。", "info"),
    "conflict": ("草稿已被修改或处理，本次操作已中止。请刷新页面核对最新内容后重试。", "error"),
    "not-found": ("未找到该模板草稿。", "error"),
    "invalid": ("草稿字段格式无效，请检查后重试。", "error"),
    "no-dir": ("系统未启用在线模板保存功能，请联系管理员检查配置。", "error"),
    "write-error": ("保存模板失败，请联系管理员检查服务器存储状态后重试。", "error"),
}


def _admin_dashboard(
    pipeline: object,
    store: SupportStore,
    *,
    principal: DashboardPrincipal,
    result: str = "",
    query_params: Mapping[str, str] | None = None,
    theme: str = "system",
    current_path: str = "/dashboard/admin",
    site_branding: SiteBrandingConfig | None = None,
    learned_targets: Sequence[tuple[str, str]] = (),
) -> str:
    metrics = store.overview_metrics()
    analytics = store.dashboard_admin_analytics(include_triage_content=True)
    notice, notice_kind = _admin_notice_from_params(result, query_params)
    date_range = str(analytics.get("date_range_label") or "近 7 日")
    snapshot = str(analytics.get("snapshot_at_utc8") or "")
    head_actions = '<a class="button button--xs button--danger-quiet" href="#history-maintenance">备份与清空历史</a>'
    main = (
        _compact_page_head(
            title="服务总览",
            subtitle=f"近 7 日 {date_range}",
            snapshot=snapshot,
            extra_meta_html=head_actions,
        )
        + render_notice_html(notice, notice_kind)
        + render_admin_overview(
            analytics,
            reply_mode_text=_reply_mode(pipeline),
            learned_targets=learned_targets,
        )
        + _admin_allowlist_panel(store, pipeline, metrics)
        + _admin_history_maintenance_panel(store)
    )
    return _page_frame(
        principal=principal,
        active="admin",
        main=f'<div class="service-overview">{main}</div>',
        footer="管理员工作视图",
        script=_ADMIN_ALLOWLIST_SCRIPT,
        theme=theme,
        current_path=current_path,
        open_case_counts=_open_case_counts_from_analytics(analytics.get("open_cases"), store),
        staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
        site_branding=site_branding,
    )


def _librarian_dashboard(
    pipeline: object,
    store: SupportStore,
    *,
    principal: DashboardPrincipal,
    before: int | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    explicit_queue_pages: frozenset[str] = frozenset(),
    focus_case: int | None = None,
    inbox_page: int = 1,
    inbox_through_seq: int | None = None,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    result: str = "",
    theme: str = "system",
    current_path: str = "/dashboard/librarian",
    announcement_status: Mapping[str, int] | None = None,
    auto_open_announcements: bool = False,
    site_branding: SiteBrandingConfig | None = None,
    quick_templates: Sequence[tuple[str, str]] = (),
) -> str:
    view = active_view if active_view in _VALID_LIBRARIAN_VIEWS else "all"
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    safe_page_size = normalize_page_size(page_size)
    can_reply = principal.has_permission(PERM_REPLY_READER)
    can_close = principal.has_permission(PERM_CLOSE_CASE)
    can_draft = principal.has_permission(PERM_DRAFT_PRESET)
    department = None if principal.is_admin else (principal.department or "")
    queue_pages = {
        "cases_page": cases_page, "emergency_page": emergency_page, "closed_page": closed_page,
    }
    if focus_case is not None and view in ("all", "cases"):
        position = store.get_librarian_case_queue_position(
            focus_case, department=department, page_size=safe_page_size,
        )
        if position is not None:
            key = f'{position["queue"]}_page'
            if key not in explicit_queue_pages:
                queue_pages[key] = int(position["page"])
            if key == "closed_page":
                show_closed = True
    analytics = store.dashboard_librarian_analytics(
        include_closed=show_closed, department=department, page_size=safe_page_size, **queue_pages,
    )
    queue_pages = {key: analytics[key] for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
    if before is None and inbox_through_seq is None and view in ("all", "inbox"):
        inbox_through_seq = store.max_librarian_inbox_seq()
    inbox_total = store.count_librarian_inbox(
        group_sessions=True,
        inbox_filter=resolved_filter, through_seq=inbox_through_seq if before is None else None,
    )
    analytics["inbox_count"] = inbox_total
    inbox_html = (
        render_inbox(
            store,
            before=before,
            page=inbox_page,
            through_seq=inbox_through_seq,
            page_size=safe_page_size,
            **queue_pages,
            can_reply=can_reply,
            can_ignore=can_close,
            active_view=view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            total_count=inbox_total,
            department=department,
        )
        if view in ("all", "inbox")
        else ""
    )
    notice, notice_kind = _LIBRARIAN_RESULT_NOTICES.get(result, ("", "info"))
    if result == "draft-created" and department not in (None, "circulation"):
        notice = "已生成常用模板草稿，供流通部或管理员审核。"
    snapshot = str(analytics.get("snapshot_at_utc8") or "")

    workbench = render_librarian_workbench(
        analytics,
        inbox_html=inbox_html,
        active_view=view,
        show_closed=show_closed,
        inbox_filter=resolved_filter,
        page_size=safe_page_size,
        **queue_pages,
        inbox_page=inbox_page,
        can_reply=can_reply,
        can_close=can_close,
        can_draft_preset=can_draft,
        department=department,
        notice=notice,
        notice_kind=notice_kind,
    )
    main = (
        _compact_page_head(
            title="待办咨询",
            subtitle=_librarian_reply_mode(pipeline),
            snapshot=snapshot,
        )
        + workbench
    )
    if can_reply and quick_templates:
        options = "".join(
            f'<option value="{escape_html(body)}">{escape_html(label)}</option>'
            for label, body in quick_templates
        )
        main += (
            '<template id="reply-templates"><div class="inbox-template-bar">'
            '<select class="form-control" data-template-select="1" aria-label="常用模板">'
            f'<option value="">选择常用模板填入…</option>{options}</select>'
            '<button class="button button--quiet button--xs" type="button" data-fill-template="1" disabled>填入回复框</button>'
            '</div></template>'
        )
    return _page_frame(
        principal=principal,
        active="librarian",
        main=main,
        footer="馆员工作视图",
        script=_LIBRARIAN_TABS_SCRIPT,
        theme=theme,
        current_path=current_path,
        open_case_counts=_open_case_counts_from_analytics(analytics.get("open_counts"), store),
        staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
        announcement_status=announcement_status,
        auto_open_announcements=auto_open_announcements,
        site_branding=site_branding,
    )


def _valid_identifier(value: str) -> bool:
    return bool(value and len(value) <= _MAX_IDENTIFIER_LENGTH and all(character.isprintable() for character in value))


def _valid_resolution_note(value: str) -> bool:
    return len(value) <= _MAX_NOTE_LENGTH and all(
        character.isprintable() or character in "\t\n\r" for character in value
    )


def _valid_reply_text(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    return len(stripped.encode("utf-8")) <= _MAX_REPLY_UTF8_BYTES


async def _read_form(request: Request, *, max_bytes: int = _MAX_FORM_BYTES, max_fields: int = 12) -> dict[str, str] | None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    try:
        raw = body.decode("utf-8")
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=max_fields)
    except (UnicodeDecodeError, ValueError):
        return None
    values: dict[str, str] = {}
    for key, value in pairs:
        if key in values:
            return None
        values[key] = value
    return values


async def _read_form_multidict(
    request: Request,
    *,
    max_bytes: int = _MAX_RICH_FORM_BYTES,
    max_fields: int = 256,
) -> dict[str, list[str]] | None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    try:
        raw = body.decode("utf-8")
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=max_fields)
    except (UnicodeDecodeError, ValueError):
        return None
    values: dict[str, list[str]] = {}
    for key, value in pairs:
        values.setdefault(key, []).append(value)
    return values


def _csrf_valid(request: Request, settings: _DashboardSettings) -> bool:
    origin = _normalize_https_origin(request.headers.get("origin", ""))
    if origin != settings.public_origin:
        return False
    fetch_site = request.headers.get("sec-fetch-site")
    return fetch_site is None or fetch_site == "same-origin"


def _redirect_admin(
    result: str,
    *,
    deleted: int | None = None,
    restored: int | None = None,
    relay: int | None = None,
    media: int | None = None,
    media_pending: int | None = None,
    assets: int | None = None,
    reason: str = "",
) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    if restored is not None:
        params.append(f"restored={max(0, int(restored))}")
    if relay is not None and int(relay) > 0:
        params.append(f"relay={int(relay)}")
    if media is not None and int(media) > 0:
        params.append(f"media={int(media)}")
    if media_pending is not None and int(media_pending) > 0:
        params.append(f"media_pending={int(media_pending)}")
    if assets is not None and int(assets) > 0:
        params.append(f"assets={int(assets)}")
    if reason:
        params.append(f"reason={quote(reason.strip(), safe='-_')}")
    return RedirectResponse(
        f"/dashboard/admin?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _redirect_users(result: str) -> RedirectResponse:
    return RedirectResponse(
        f"/dashboard/admin/users?result={result}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _announcement_filters(values: Mapping[str, str]) -> tuple[str, int]:
    active_filter = values.get("filter", "all").strip().lower()
    if active_filter not in VALID_ANNOUNCEMENT_FILTERS:
        active_filter = "all"
    page = _parse_positive_page(values.get("page"), maximum=_MAX_SQLITE_INTEGER)
    return active_filter, page


def _redirect_announcements(
    result: str,
    *,
    active_filter: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
    edit_id: int = 0,
    compose: bool = False,
) -> RedirectResponse:
    params: list[str] = []
    if edit_id:
        params.append(f"edit={edit_id}")
    if compose:
        params.append("compose=1")
    if active_filter == "pinned":
        params.append("filter=pinned")
    if page > 1:
        params.append(f"page={page}")
    if result:
        params.append(f"result={quote(result, safe='-_')}")
    query = f"?{'&'.join(params)}" if params else ""
    anchor = f"#announcement-{int(anchor_id)}" if anchor_id and anchor_id > 0 else ""
    return RedirectResponse(
        f"/dashboard/announcements{query}{anchor}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _staff_feedback_filters(
    values: Mapping[str, str], *, prefix: str = "",
) -> tuple[str, str, int]:
    status = values.get(f"{prefix}status", "all").strip().lower()
    category = values.get(f"{prefix}category", "all").strip().lower()
    try:
        page = max(1, int(values.get(f"{prefix}page", "1")))
    except ValueError:
        page = 1
    return (
        status if status in VALID_STAFF_FEEDBACK_STATUS_FILTERS else "all",
        category if category in VALID_STAFF_FEEDBACK_CATEGORY_FILTERS else "all",
        page,
    )


def _staff_feedback_read_tag(
    key: bytes, username: str, filters: tuple[str, str, int], snapshot: str,
) -> str:
    payload = json.dumps((username, filters, snapshot)).encode()
    return hmac.digest(key, payload, "sha256").hex()


def _staff_feedback_redirect_url(
    result: str,
    *,
    status: str = "all",
    category: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
) -> str:
    params: list[str] = []
    if status in VALID_STAFF_FEEDBACK_STATUS_FILTERS and status != "all":
        params.append(f"status={quote(status, safe='')}")
    if category in VALID_STAFF_FEEDBACK_CATEGORY_FILTERS and category != "all":
        params.append(f"category={quote(category, safe='')}")
    if result:
        params.append(f"result={quote(result, safe='-_')}")
    anchor = ""
    if anchor_id and anchor_id > 0:
        params.append(f"focus={anchor_id}")
        anchor = f"#staff-feedback-{anchor_id}"
    elif page > 1:
        params.append(f"page={page}")
    query = f"?{'&'.join(params)}" if params else ""
    return f"/dashboard/staff-feedback{query}{anchor}"


def _redirect_staff_feedback(
    result: str,
    *,
    status: str = "all",
    category: str = "all",
    page: int = 1,
    anchor_id: int | None = None,
) -> RedirectResponse:
    return RedirectResponse(
        _staff_feedback_redirect_url(
            result,
            status=status,
            category=category,
            page=page,
            anchor_id=anchor_id,
        ),
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _safe_content_disposition(disposition: str, filename: str, fallback_ext: str) -> str:
    clean_name = sanitize_attachment_display_name(filename, fallback_ext=fallback_ext)
    ascii_ext = fallback_ext if fallback_ext.startswith(".") else (f".{fallback_ext}" if fallback_ext else "")
    ascii_fallback = f"attachment{ascii_ext}"
    encoded_utf8 = quote(clean_name, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'


def _librarian_redirect_kwargs(
    form: Mapping[str, str],
    query_params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    def _pick(key: str, default: str = "") -> str:
        raw = form.get(key)
        if raw is not None and raw.strip():
            return raw.strip()
        if query_params is not None:
            qraw = query_params.get(key)
            if qraw is not None and qraw.strip():
                return qraw.strip()
        return default

    view = _pick("view", "all").lower()
    if view not in _VALID_LIBRARIAN_VIEWS:
        view = "all"
    return {
        "view": view,
        "show_closed": _pick("show").lower() == "all",
        "inbox_filter": normalize_inbox_filter(_pick("inbox_filter")),
        "page_size": normalize_page_size(_pick("page_size"), default=PAGE_SIZE),
        **{
            key: _parse_positive_page(_pick(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        },
        "inbox_page": _parse_inbox_page(_pick("inbox_page"))[0],
    }


def _redirect_librarian(
    result: str,
    *,
    view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    inbox_page: int = 1,
) -> RedirectResponse:
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    params: list[str] = []
    if view in ("cases", "inbox", "feedback"):
        params.append(f"view={view}")
    if show_closed:
        params.append("show=all")
    if resolved_filter != INBOX_FILTER_ALL:
        params.append(f"inbox_filter={resolved_filter}")
    if page_size != PAGE_SIZE:
        params.append(f"page_size={int(page_size)}")
    if cases_page > 1:
        params.append(f"cases_page={int(cases_page)}")
    if emergency_page > 1:
        params.append(f"emergency_page={int(emergency_page)}")
    if closed_page > 1:
        params.append(f"closed_page={int(closed_page)}")
    if inbox_page > 1:
        params.append(f"inbox_page={int(inbox_page)}")
    params.append(f"result={result}")
    return RedirectResponse(
        f"/dashboard/librarian?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _redirect_presets(
    result: str,
    *,
    tab: str = "draft",
    draft_id: int | None = None,
) -> RedirectResponse:
    safe_tab = tab if tab in _VALID_PRESET_TABS else "draft"
    url = f"/dashboard/presets?tab={safe_tab}&result={result}"
    if draft_id is not None and draft_id > 0:
        url += f"&draft_id={draft_id}#preset-draft-{draft_id}"
    return RedirectResponse(
        url,
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _redirect_rag(
    result: str,
    *,
    tab: str = "all",
    saved: int | None = None,
    skipped: int | None = None,
    deleted: int | None = None,
    promoted: int | None = None,
    moved: int | None = None,
) -> RedirectResponse:
    safe_tab = tab if tab in VALID_RAG_TABS else "all"
    params = [f"tab={safe_tab}", f"result={quote(result, safe='-_')}"]
    if saved is not None:
        params.append(f"saved={max(0, int(saved))}")
    if skipped is not None:
        params.append(f"skipped={max(0, int(skipped))}")
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    if promoted is not None:
        params.append(f"promoted={max(0, int(promoted))}")
    if moved is not None:
        params.append(f"moved={max(0, int(moved))}")
    return RedirectResponse(
        f"/dashboard/admin/rag?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _rag_paths_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path, Path | None, Path | None, Path, Path]:
    """Return (corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, runtime_index_dir, staged_dir)."""
    responder = _responder_from_request(request)
    corpus_dir = getattr(responder, "corpus_dir", None)
    if not isinstance(corpus_dir, Path):
        corpus_dir = Path(os.environ.get("SUPPORT_CORPUS_DIR", "rag-poc/corpus"))

    dynamic_corpus_dir = getattr(responder, "dynamic_corpus_dir", None)
    if not isinstance(dynamic_corpus_dir, Path):
        dyn_corpus_raw = os.environ.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
        if dyn_corpus_raw:
            dynamic_corpus_dir = Path(dyn_corpus_raw)
        elif store is not None:
            dynamic_corpus_dir = store.db_path.parent / "corpus"
        else:
            dynamic_corpus_dir = Path("data/dynamic-corpus")

    dynamic_presets_dir = _dynamic_presets_dir(request, store)

    runtime_index_dir = getattr(responder, "runtime_index_dir", None)
    if not isinstance(runtime_index_dir, Path):
        rt_idx_raw = os.environ.get("SUPPORT_RUNTIME_INDEX_DIR", "").strip()
        if rt_idx_raw:
            runtime_index_dir = Path(rt_idx_raw)
        elif store is not None:
            runtime_index_dir = store.db_path.parent / "index_v2"
        else:
            runtime_index_dir = Path("data/runtime-index")

    knowledge = getattr(responder, "knowledge_responder", None)
    active_index_dir = getattr(knowledge, "index_dir", None)
    if not isinstance(active_index_dir, Path):
        if (runtime_index_dir / "docstore.json").is_file():
            active_index_dir = runtime_index_dir
        else:
            baseline_index_dir = getattr(responder, "baseline_index_dir", None)
            if isinstance(baseline_index_dir, Path):
                active_index_dir = baseline_index_dir
            else:
                index_raw = os.environ.get("SUPPORT_INDEX_DIR", "rag-poc/index_v2").strip()
                active_index_dir = Path(index_raw) if index_raw else None
    elif (runtime_index_dir / "docstore.json").is_file() and active_index_dir != runtime_index_dir:
        active_index_dir = runtime_index_dir

    article_store = getattr(request.app.state, "article_store", None)
    staged_dir = getattr(article_store, "root_dir", None)
    if not isinstance(staged_dir, Path):
        articles_raw = os.environ.get("SUPPORT_ARTICLES_DIR", "").strip()
        if articles_raw:
            staged_dir = Path(articles_raw)
        elif store is not None:
            staged_dir = store.db_path.parent / "articles"
        else:
            staged_dir = Path("data/articles")
    return corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, runtime_index_dir, staged_dir


def _extra_asset_paths_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path, Path | None]:
    """Return `(templates_dir, filters_dir, seed_assets_dir)` using defensive responder/env/store resolution."""
    responder = _responder_from_request(request)

    templates_dir = getattr(responder, "templates_dir", None)
    if not isinstance(templates_dir, Path):
        tpl_raw = os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip()
        if tpl_raw:
            templates_dir = Path(tpl_raw)
        elif store is not None:
            templates_dir = store.db_path.parent / "templates"
        else:
            templates_dir = Path("data/templates")

    filters_dir = getattr(responder, "filters_dir", None)
    if not isinstance(filters_dir, Path):
        flt_raw = os.environ.get("SUPPORT_FILTERS_DIR", "").strip()
        if flt_raw:
            filters_dir = Path(flt_raw)
        elif store is not None:
            filters_dir = store.db_path.parent / "filters"
        else:
            filters_dir = Path("data/filters")

    seed_assets_dir = getattr(responder, "seed_assets_dir", None)
    if not isinstance(seed_assets_dir, Path):
        seed_raw = os.environ.get("SUPPORT_SEED_ASSETS_DIR", "").strip()
        if seed_raw:
            seed_assets_dir = Path(seed_raw)
        else:
            default_seed = Path(__file__).resolve().parents[1] / "data" / "seed-assets"
            seed_assets_dir = default_seed if default_seed.is_dir() else None

    return templates_dir, filters_dir, seed_assets_dir


def _templates_dir_active_for_presets(
    request: Request,
    templates_dir: Path | None,
) -> bool:
    if templates_dir is None:
        return False
    responder = _responder_from_request(request)
    return bool(
        templates_dir.is_dir()
        or isinstance(getattr(responder, "templates_dir", None), Path)
        or hasattr(responder, "reload_templates")
        or bool(os.environ.get("SUPPORT_TEMPLATES_DIR", "").strip())
    )


def _eval_dir_from_request(request: Request, store: SupportStore | None) -> Path:
    workspace = getattr(request.app.state, "eval_workspace", None)
    if isinstance(workspace, EvalWorkspace):
        return workspace.runtime_dir
    explicit_dir = getattr(request.app.state, "eval_dir", None)
    if isinstance(explicit_dir, Path):
        return explicit_dir
    runtime_raw = os.environ.get("SUPPORT_EVAL_DIR", "").strip()
    if runtime_raw:
        return Path(runtime_raw)
    if store is not None and getattr(store, "db_path", None):
        return Path(store.db_path).parent / "eval"
    return Path(__file__).resolve().parents[1] / "data" / "eval" / "runtime"


def _eval_cases_path_from_request(request: Request) -> Path:
    explicit = getattr(request.app.state, "eval_cases_path", None)
    if isinstance(explicit, Path):
        return explicit
    existing_ws = getattr(request.app.state, "eval_workspace", None)
    if isinstance(existing_ws, EvalWorkspace):
        return existing_ws.active_cases_path()
    store = _store_from_request(request)
    eval_dir = _eval_dir_from_request(request, store)
    return resolve_active_eval_cases_path(eval_seed_cases_path(), eval_dir)


class _BaseContextValidationError(ValueError):
    pass


def _base_context_for_edit(path: Path) -> tuple[str, str]:
    try:
        content = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        content = PromptCatalog.from_dir(None).base_context
        return content, markdown_edit_revision(content, is_dynamic=False)
    return content, markdown_edit_revision(content, is_dynamic=True)


def _prompt_policy_dirs_from_request(
    request: Request, store: SupportStore | None
) -> tuple[Path, Path]:
    """Return `(prompts_dir, policies_dir)` using defensive responder/env/store resolution."""
    responder = _responder_from_request(request)

    prompts_dir = getattr(responder, "prompts_dir", None)
    if not isinstance(prompts_dir, Path):
        prm_raw = os.environ.get("SUPPORT_PROMPTS_DIR", "").strip()
        if prm_raw:
            prompts_dir = Path(prm_raw)
        elif store is not None:
            prompts_dir = store.db_path.parent / "prompts"
        else:
            prompts_dir = Path("data/prompts")

    policies_dir = getattr(responder, "policies_dir", None)
    if not isinstance(policies_dir, Path):
        pol_raw = os.environ.get("SUPPORT_POLICIES_DIR", "").strip()
        if pol_raw:
            policies_dir = Path(pol_raw)
        elif store is not None:
            policies_dir = store.db_path.parent / "policies"
        else:
            policies_dir = Path("data/policies")

    return prompts_dir, policies_dir


def _active_template_catalog(request: Request, store: SupportStore | None) -> TemplateCatalog | None:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_template_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, TemplateCatalog):
            return cat
    templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
    if templates_dir.is_dir():
        return TemplateCatalog.from_dir(templates_dir)
    return None


def _active_filter_rule_catalog(request: Request, store: SupportStore | None) -> FilterRuleCatalog | None:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, FilterRuleCatalog):
            return cat
    _, filters_dir, _ = _extra_asset_paths_from_request(request, store)
    if filters_dir.is_dir():
        return FilterRuleCatalog.from_dir(filters_dir)
    return None


def _learned_target_options(request: Request, store: SupportStore) -> list[tuple[str, str]]:
    catalog = _active_preset_catalog(request)
    tpl_cat = _active_template_catalog(request, store)
    filter_cat = _active_filter_rule_catalog(request, store)
    builtin_overrides = dict(store.get_builtin_template_overrides())
    templates = build_target_template_registry(
        catalog,
        builtin_overrides=builtin_overrides,
        template_catalog=tpl_cat,
        filter_rule_catalog=filter_cat,
    )
    return [(t.target_key, f"{t.group_label} · {t.title}") for t in templates if t.target_kind != "onsite"]


def _inbox_quick_templates(request: Request, store: SupportStore) -> list[tuple[str, str]]:
    catalog = _active_preset_catalog(request)
    tpl_cat = _active_template_catalog(request, store)
    overrides = store.get_builtin_template_overrides()
    items: list[tuple[str, str]] = []
    for preset in sorted(catalog.presets, key=lambda p: (p.title, p.preset_id)):
        body = str(preset.body or "").strip()
        if body:
            items.append((f"1. {preset.title}", body))
    builtin_specs = (
        ("feedback", "意见反馈回执", FEEDBACK_RECEIVED_REPLY),
        ("vague_complaint", "模糊抱怨引导", VAGUE_COMPLAINT_REPLY),
        ("unknown", "超出服务范围引导", UNKNOWN_SCOPE_TEMPLATE_REPLY),
    )
    for tid, title, default_body in builtin_specs:
        body = ""
        if tpl_cat is not None:
            body = str(tpl_cat.get_reply(tid) or "").strip()
        if not body:
            body = str(overrides.get(tid) or "").strip() or default_body
        items.append((f"内置 · {title}", body))
    return items


def _active_prompt_catalog(request: Request, store: SupportStore | None = None) -> PromptCatalog:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_prompt_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, PromptCatalog):
            return cat
    direct = getattr(responder, "prompt_catalog", None) if responder is not None else None
    if isinstance(direct, PromptCatalog):
        return direct
    prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
    if prompts_dir.is_dir():
        return PromptCatalog.from_dir(prompts_dir)
    return PromptCatalog.from_dir(None)


def _active_policy_catalog(request: Request, store: SupportStore | None = None) -> PolicyCatalog:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        if isinstance(cat, PolicyCatalog):
            return cat
    direct = getattr(responder, "policy_catalog", None) if responder is not None else None
    if isinstance(direct, PolicyCatalog):
        return direct
    _, policies_dir = _prompt_policy_dirs_from_request(request, store)
    if policies_dir.is_dir():
        return PolicyCatalog.from_dir(policies_dir)
    return PolicyCatalog.default()


def _site_branding_from_request(
    request: Request, store: SupportStore | None = None
) -> SiteBrandingConfig:
    responder = _responder_from_request(request)
    get_fn = getattr(responder, "get_policy_catalog", None) if responder is not None else None
    if callable(get_fn):
        cat = get_fn()
        branding = getattr(cat, "site_branding", None)
        if isinstance(branding, SiteBrandingConfig):
            return branding
    catalog = _active_policy_catalog(request, store)
    branding = getattr(catalog, "site_branding", None)
    if isinstance(branding, SiteBrandingConfig):
        return branding
    return PolicyCatalog.default().site_branding


def _rag_promotion_manager_from_request(
    request: Request, store: SupportStore | None
) -> RagPromotionManager:
    existing = getattr(request.app.state, "rag_promotion_manager", None)
    if isinstance(existing, RagPromotionManager):
        if existing.db_path is None and store is not None:
            existing.db_path = store.db_path
        return existing
    corpus_dir, dynamic_corpus_dir, _, _, runtime_index_dir, staged_dir = _rag_paths_from_request(
        request, store
    )
    prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
    responder = _responder_from_request(request)
    reload_fn = getattr(responder, "reload_knowledge_index", None) if responder is not None else None
    extra_mgr_kwargs = _filter_supported_kwargs(
        RagPromotionManager.__init__,
        {"prompts_dir": prompts_dir, "policies_dir": policies_dir},
    )
    manager = RagPromotionManager(
        corpus_dir=corpus_dir,
        dynamic_corpus_dir=dynamic_corpus_dir,
        runtime_index_dir=runtime_index_dir,
        staged_dir=staged_dir,
        reload_index_fn=reload_fn,
        db_path=store.db_path if store is not None else None,
        **extra_mgr_kwargs,
    )
    request.app.state.rag_promotion_manager = manager
    return manager


_MAX_MULTIPART_PARTS = 256
_MAX_MULTIPART_PART_HEADER_BYTES = 64 * 1024


def _extract_multipart_boundary(content_type: str) -> bytes | None:
    """Extract RFC 2046 boundary bytes from a ``multipart/form-data`` Content-Type header."""
    raw_ct = (content_type or "").strip()
    if not raw_ct or "\r" in raw_ct or "\n" in raw_ct:
        return None
    if not raw_ct.lower().startswith("multipart/form-data"):
        return None
    try:
        header_msg = BytesHeaderParser(policy=email_default_policy).parsebytes(
            f"Content-Type: {raw_ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        )
        if header_msg.get_content_type() != "multipart/form-data":
            return None
        boundary = header_msg.get_boundary()
    except Exception:
        return None
    if (
        not isinstance(boundary, str)
        or not boundary
        or not boundary.strip()
        or "\r" in boundary
        or "\n" in boundary
    ):
        return None
    try:
        return boundary.encode("latin-1")
    except UnicodeEncodeError:
        return None


def _match_multipart_delimiter_tail(
    body: bytearray, after_delim: int, body_len: int
) -> tuple[str | None, int]:
    """Classify bytes immediately following ``--<boundary>`` as ``'part'``, ``'close'``, or ``None``."""
    if after_delim + 2 <= body_len and body[after_delim] == 45 and body[after_delim + 1] == 45:
        pos = after_delim + 2
        while pos < body_len and body[pos] in (32, 9):
            pos += 1
        if (
            pos == body_len
            or body[pos] == 10
            or (body[pos] == 13 and (pos + 1 == body_len or body[pos + 1] == 10))
        ):
            return "close", pos
        return None, -1
    pos = after_delim
    while pos < body_len and body[pos] in (32, 9):
        pos += 1
    if pos + 1 < body_len and body[pos] == 13 and body[pos + 1] == 10:
        return "part", pos + 2
    if pos < body_len and body[pos] == 10:
        return "part", pos + 1
    return None, -1


def _decode_multipart_payload(part_view: memoryview, cte: str) -> bytes | None:
    if cte == "base64":
        compact = part_view.tobytes().translate(None, b" \t\r\n")
        try:
            return base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            return None
    if cte == "quoted-printable":
        return quopri.decodestring(part_view.tobytes())
    return part_view.tobytes()


def _parse_multipart_body(
    body: bytearray,
    boundary: bytes,
    *,
    file_field: str | None = None,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Scan a buffered ``multipart/form-data`` payload directly in bytes without decoding bodies to ``str``."""
    delimiter = b"--" + boundary
    delim_len = len(delimiter)
    nl_delim = b"\n" + delimiter
    body_len = len(body)
    header_parser = BytesHeaderParser(policy=email_default_policy)

    mv = memoryview(body)
    try:
        search_pos = 0
        part_start = -1
        while True:
            idx = body.find(delimiter, search_pos)
            if idx == -1:
                return {}, [], 400
            if idx == 0 or body[idx - 1] == 10:
                kind, next_pos = _match_multipart_delimiter_tail(body, idx + delim_len, body_len)
                if kind == "part":
                    part_start = next_pos
                    break
                if kind == "close":
                    return {}, [], 400
            search_pos = idx + 1

        fields: dict[str, str] = {}
        uploads: list[tuple[str, bytes]] = []
        parts_seen = 0

        while True:
            parts_seen += 1
            if parts_seen > _MAX_MULTIPART_PARTS or part_start >= body_len:
                return {}, [], 400

            if part_start + 1 < body_len and body[part_start] == 13 and body[part_start + 1] == 10:
                header_end = part_start
                payload_start = part_start + 2
            elif body[part_start] == 10:
                header_end = part_start
                payload_start = part_start + 1
            else:
                header_limit = min(body_len, part_start + _MAX_MULTIPART_PART_HEADER_BYTES)
                crlf_sep = body.find(b"\r\n\r\n", part_start, header_limit)
                lf_sep = body.find(b"\n\n", part_start, header_limit)
                if crlf_sep != -1 and (lf_sep == -1 or crlf_sep < lf_sep):
                    header_end = crlf_sep
                    payload_start = crlf_sep + 4
                elif lf_sep != -1:
                    header_end = lf_sep
                    payload_start = lf_sep + 2
                else:
                    return {}, [], 400

                hdr_scan = part_start - 1
                while True:
                    d_nl = body.find(nl_delim, hdr_scan, header_end)
                    if d_nl == -1:
                        break
                    d_kind, _ = _match_multipart_delimiter_tail(body, d_nl + 1 + delim_len, body_len)
                    if d_kind is not None:
                        return {}, [], 400
                    hdr_scan = d_nl + 1

            scan_pos = payload_start - 1
            next_kind: str | None = None
            next_pos = -1
            payload_end = -1
            while True:
                nl_idx = body.find(nl_delim, scan_pos)
                if nl_idx == -1:
                    return {}, [], 400
                cand_kind, cand_next = _match_multipart_delimiter_tail(
                    body, nl_idx + 1 + delim_len, body_len
                )
                if cand_kind is not None:
                    next_kind = cand_kind
                    next_pos = cand_next
                    if nl_idx < payload_start:
                        payload_end = payload_start
                    elif nl_idx > payload_start and body[nl_idx - 1] == 13:
                        payload_end = nl_idx - 1
                    else:
                        payload_end = nl_idx
                    break
                scan_pos = nl_idx + 1

            if header_end > part_start:
                try:
                    part_headers = header_parser.parsebytes(mv[part_start:header_end].tobytes() + b"\r\n")
                    field_name = part_headers.get_param("name", header="content-disposition")
                    filename = part_headers.get_filename()
                    cte = str(part_headers.get("content-transfer-encoding") or "").strip().lower()
                except Exception:
                    return {}, [], 400
                if isinstance(field_name, str) and field_name:
                    if not (filename is not None and file_field is not None and field_name != file_field):
                        payload_bytes = _decode_multipart_payload(mv[payload_start:payload_end], cte)
                        if payload_bytes is None:
                            return {}, [], 400
                        if filename is not None:
                            if filename.strip() or payload_bytes:
                                uploads.append((filename, payload_bytes))
                        else:
                            fields[field_name] = payload_bytes.decode("utf-8", errors="replace").strip()

            if next_kind == "close":
                return fields, uploads, 200
            part_start = next_pos
    finally:
        mv.release()
        body.clear()


async def _read_multipart_uploads(
    request: Request,
    *,
    max_bytes: int = _MAX_UPLOAD_REQUEST_BYTES,
    file_field: str | None = None,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Parse ``multipart/form-data`` via binary boundary scanning with strict size cap."""
    boundary = _extract_multipart_boundary(request.headers.get("content-type", ""))
    if boundary is None:
        return {}, [], 400
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            body.clear()
            return {}, [], 413
        body.extend(chunk)
    if not body:
        return {}, [], 400
    return await asyncio.to_thread(
        _parse_multipart_body,
        body,
        boundary,
        file_field=file_field,
    )


async def _parse_librarian_reply_submission(
    request: Request,
) -> tuple[dict[str, str], list[tuple[str, bytes]], int]:
    """Parse either urlencoded or multipart librarian reply submission (zero or more `reply_image` files)."""
    content_type = (request.headers.get("content-type") or "").strip().lower()
    if content_type.startswith("multipart/form-data"):
        fields, uploads, status = await _read_multipart_uploads(
            request,
            max_bytes=_MAX_REPLY_MULTIPART_BYTES,
            file_field="reply_image",
        )
        if status != 200:
            return {}, [], status
        image_uploads: list[tuple[str, bytes]] = []
        for idx, (filename, payload_bytes) in enumerate(uploads, start=1):
            if payload_bytes:
                clean_name = (filename or "").strip() or f"reply-{idx}.png"
                image_uploads.append((clean_name, payload_bytes))
        return fields, image_uploads, 200

    form = await _read_form(request, max_bytes=16384, max_fields=16)
    if form is None:
        return {}, [], 400
    return form, [], 200


def _librarian_reply_response(
    code: str,
    *,
    wants_json: bool,
    redir_kw: Mapping[str, Any],
    message_override: str = "",
) -> Response:
    if not wants_json:
        return _redirect_librarian(code, **redir_kw)
    msg, kind = _LIBRARIAN_RESULT_NOTICES.get(code, ("操作已完成。", "info"))
    if message_override:
        msg = message_override
    status_code = _LIBRARIAN_REPLY_JSON_STATUS_MAP.get(code, 400)
    return JSONResponse(
        {
            "ok": status_code == 200,
            "result": code,
            "message": msg,
            "kind": kind,
        },
        status_code=status_code,
        headers=_SECURITY_HEADERS,
    )


def _librarian_delivery_error(delivery: Mapping[str, Any], reply_result: Callable[..., Response]) -> Response:
    if delivery.get("unknown_count") or delivery.get("status") == "unknown":
        return reply_result("send-unknown")
    if delivery.get("partial_sent"):
        return reply_result(
            "partial-sent",
            message_override=f"已成功发送 {delivery['sent_count']}/{delivery['expected_count']} 条回复，其余内容发送失败，请稍后单独补发。",
        )
    return reply_result("send-failed")


def _librarian_reply_success_code(store: SupportStore, case_id: int | None) -> str:
    case = store.get_staff_case_target(case_id) if case_id is not None else None
    if case:
        if case["status"] == "closed":
            return "reply-sent-closed"
        if case["status"] == "open" and case["needs_campus"] and not case["campus"]:
            return "replied-campus-pending"
        if case["status"] == "open":
            return "reply-sent-followup"
    return "replied"


def _parse_non_negative_notice_int(raw: str | None, *, default: int = 0) -> int:
    text = str(raw or "").strip()
    if not text or len(text) > 12 or not (text.isascii() and text.isdigit()):
        return default
    return int(text)


def _rag_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    saved = _parse_non_negative_notice_int(params.get("saved"), default=0)
    skipped = _parse_non_negative_notice_int(params.get("skipped"), default=0)
    if result == "uploaded":
        if skipped > 0:
            return f"已成功导入 {saved} 篇 Markdown 文档到暂存区，跳过 {skipped} 个无效文件。", "warn"
        return f"已成功导入 {saved} 篇 Markdown 文档到暂存区（未自动改动线上向量索引）。", "success"
    if result == "upload-archive-full":
        capacity_notice = "暂存目录已达容量上限，请先分流或移除暂存文档。"
        if saved:
            return f"已导入 {saved} 个 Markdown 文件，跳过 {skipped} 个文件。{capacity_notice}", "warn"
        return capacity_notice, "error"
    if result == "upload-empty":
        return "没有可保存的有效 .md 文件（仅支持 UTF-8 编码、≤ 512 KiB 的 .md / .markdown 文件）。", "error"
    if result == "upload-too-large":
        return "上传总大小超过 4 MiB 上限，请分批上传。", "error"
    if result == "deleted":
        return "已从暂存区移除该文档。", "success"
    if result == "edited":
        return "格式校验通过，已保存暂存 Markdown 文档。", "success"
    if result == "preset-saved":
        return "固定答案卡片已通过 Markdown 校验并保存，已热重载生效。", "success"
    if result == "preset-created":
        return "新 1. 标准答案卡片已通过确定性校验并发布，已热重载生效。", "success"
    if result == "preset-deleted":
        return "已移除该 1. 标准答案卡片并热重载生效。", "success"
    if result == "preset-delete-failed":
        return "移除标准答案卡片后重载失败，已自动回滚原文件，请检查日志后重试。", "error"
    if result == "preset-no-dir":
        return "未配置动态预设目录，无法保存固定答案卡片。", "error"
    if result == "corpus-saved":
        return "文档已通过格式校验并保存至语料目录。", "success"
    if result == "corpus-saved-rebuild":
        return "0. 向量检索文档已保存，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-created":
        return "新语料文档已创建并保存。", "success"
    if result == "corpus-created-rebuild":
        return "新 0. 向量检索文档已创建，正在后台自动重建向量索引并热重载。", "success"
    if result == "template-saved":
        return "固定回复模板已通过校验并保存。", "success"
    if result == "template-created":
        return "自定义固定回复模板已创建，不会自动发送。", "success"
    if result == "template-reset":
        return "系统必选固定模板已恢复为默认文案并立即生效。", "success"
    if result == "template-deleted":
        return "已移除该自定义固定模板。", "success"
    if result == "template-protected":
        return "系统必选固定模板受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "filter-saved":
        return "过滤规则已通过安全与回归校验并保存，已立即热重载生效。", "success"
    if result == "filter-created":
        return "新过滤规则已通过校验并创建，已立即热重载生效。", "success"
    if result == "filter-toggled-on":
        return "过滤规则已启用并立即热重载生效。", "success"
    if result == "filter-toggled-off":
        return "过滤规则已停用并立即热重载生效。", "success"
    if result == "filter-reset":
        return "过滤规则已恢复为默认配置并热重载生效。", "success"
    if result == "filter-deleted":
        return "已移除该过滤规则并热重载生效。", "success"
    if result == "filter-protected":
        return "内置过滤规则不能移除。可编辑、启停或恢复默认。", "error"
    if result == "filter-regression-blocked":
        return "该高风险过滤规则变更触发了评测题库回归拦截，操作已中止；请进入规则编辑页查看具体冲突用例。", "error"
    if result == "filter-regression-unavailable":
        return "评测题库不可用，无法校验高风险过滤规则，操作已中止。请修复题库后重试，或在规则编辑页确认跳过校验。", "error"
    if result == "base-context-saved":
        return "馆内常识（BASE.md）已保存并重新加载。", "success"
    if result == "prompt-saved":
        return "LLM 提示词已通过校验并保存。", "success"
    if result == "prompt-created":
        return "自定义 LLM 提示词已创建，不参与模型调用。", "success"
    if result == "prompt-reset":
        return "系统必需提示词已恢复为默认配置并立即生效。", "success"
    if result == "prompt-deleted":
        return "已移除该自定义 LLM 提示词。", "success"
    if result == "prompt-protected":
        return "系统必需提示词受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "policy-saved":
        return "策略规则已通过校验并保存。", "success"
    if result == "policy-created":
        return "自定义策略规则已创建，不会自动执行。", "success"
    if result == "policy-reset":
        return "系统必需策略规则已恢复为默认配置并立即生效。", "success"
    if result == "policy-deleted":
        return "已移除该自定义策略规则。", "success"
    if result == "policy-protected":
        return "系统必需策略规则受保护，禁止删除；如需还原请点击「恢复默认」。", "error"
    if result == "imported":
        if skipped > 0:
            return f"已成功导入 {saved} 个 Markdown 资产并热重载生效，跳过 {skipped} 个无效或未通过校验的文件。", "warn"
        return f"已成功导入 {saved} 个 Markdown 资产并热重载生效。", "success"
    if result == "imported-rebuild":
        if skipped > 0:
            return f"已导入 {saved} 个 Markdown 资产并触发后台向量索引重建，跳过 {skipped} 个无效或未通过校验的文件。", "warn"
        return f"已导入 {saved} 个 Markdown 资产，相关规则已热重载，正在后台重建向量索引。", "success"
    if result == "upload-unsafe-zip":
        return "导入中止：压缩包格式损坏、包含路径穿越/符号链接条目或超出安全解压上限。", "error"
    if result == "upload-conflict":
        return "导入中止：本批次有多个文件指向同一资产，未写入任何文件。请移除重复项后重试。", "error"
    if result == "batch-deleted":
        deleted_count = _parse_non_negative_notice_int(params.get("deleted"), default=0)
        return f"已从暂存区批量移除 {deleted_count} 篇文档。", "success"
    if result == "batch-empty":
        return "未勾选任何可删除的暂存文档。", "warn"
    if result == "promoted-tier2":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已分流 {count} 篇文档至 0. 向量检索语料，正在后台自动重建向量索引并热重载。", "success"
    if result == "promoted-preset":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已将 {count} 篇文档转为 1. 固定答案草稿，请前往「标准模板」页复核别名并发布热重载。", "success"
    if result == "promoted-background":
        count = _parse_non_negative_notice_int(params.get("promoted"), default=1)
        return f"已分流 {count} 篇文档至 9. 背景参考资料（不入向量库）。", "success"
    if result == "promote-empty":
        return "没有可分流的有效文档（空正文/纯图文档不支持分流，或未勾选文件）。", "warn"
    if result == "dynamic-deleted":
        return "已移除动态入库文档（若属 0. 向量库，已自动触发后台索引重建）。", "success"
    if result == "dynamic-batch-deleted":
        deleted_count = _parse_non_negative_notice_int(params.get("deleted"), default=0)
        return f"已批量移除 {deleted_count} 篇动态入库文档（若含 0. 向量库文档，已自动触发后台索引重建）。", "success"
    if result == "dynamic-batch-empty":
        return "未勾选任何可移除的动态入库文档。", "warn"
    if result == "corpus-moved-tier2":
        moved_count = _parse_non_negative_notice_int(params.get("moved"), default=1)
        if skipped > 0:
            return f"已转移 {moved_count} 篇文档至 0. 向量检索语料并启动后台索引重建，跳过 {skipped} 篇冲突或未通过校验的文件。", "warn"
        return f"已转移 {moved_count} 篇文档至 0. 向量检索语料，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-moved-background":
        moved_count = _parse_non_negative_notice_int(params.get("moved"), default=1)
        if skipped > 0:
            return f"已转移 {moved_count} 篇文档至 9. 背景参考资料并启动后台索引重建，跳过 {skipped} 篇冲突或异常文件。", "warn"
        return f"已转移 {moved_count} 篇文档至 9. 背景参考资料，正在后台自动重建向量索引并热重载。", "success"
    if result == "corpus-move-conflict":
        return "转移失败：目标分类下已存在同名文档，请先重命名或移除目标文件后再试。", "error"
    if result == "corpus-move-invalid":
        return "转移失败：文档存在编码错误、Frontmatter 语法异常或正文为空，请先点击「编辑」修复后再转入向量检索。", "error"
    if result == "corpus-move-empty":
        return "未找到可转移的有效语料文档（请先勾选文档或确认文档位于可写目录）。", "warn"
    if result == "rebuild-started":
        return "已触发后台向量索引重建，完成后自动热重载线上检索器。", "info"
    if result == "manifest-corrupt":
        return "暂存区索引文件（manifest.json）损坏或无法读取，操作已中止，请管理员检查修复。", "error"
    if result == "not-found":
        return "未找到指定的文档或文件名不合法。", "error"
    return "", "info"


def _monitor_from_request(request: Request) -> ServiceMonitor | None:
    existing = getattr(request.app.state, "service_monitor", None)
    if isinstance(existing, ServiceMonitor):
        return existing
    store = _store_from_request(request)
    if store is None:
        return None
    pipeline = getattr(request.app.state, "support_pipeline", None)
    responder = _responder_from_request(request)
    _, _, _, index_dir, _, _ = _rag_paths_from_request(request, store)
    relay_store = getattr(request.app.state, "relay_store", None)
    relay_log_path = getattr(relay_store, "log_path", None)
    model_registry = getattr(request.app.state, "model_registry", None)
    monitor = ServiceMonitor(
        store,
        pipeline=pipeline,
        responder=responder,
        model_registry=model_registry,
        index_dir=index_dir,
        relay_log_path=relay_log_path,
        enabled=False,
    )
    request.app.state.service_monitor = monitor
    return monitor


def _redirect_monitor(
    result: str,
    *,
    service_key: str = "",
    mode: str = "",
    filter_mode: str = "",
) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if service_key:
        params.append(f"service={quote(service_key, safe='-_')}")
    if mode in {"light", "deep"}:
        params.append(f"mode={mode}")
    if filter_mode == "abnormal":
        params.append("filter=abnormal")
    return RedirectResponse(
        f"/dashboard/admin/monitor?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _monitor_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    mode_label = "深度验证" if (params.get("mode") or "").strip().lower() == "deep" else "轻量探活"
    service_key = (params.get("service") or "").strip()
    spec = SERVICE_SPECS_BY_KEY.get(service_key)
    service_name = spec.name if spec is not None else service_key
    if result == "probed-all":
        return f"已完成全部内置服务的{mode_label}并写入历史记录。", "success"
    if result == "probed-ai":
        return "已完成全部 AI 模型 API 的深度验证（决策模型、RAG LLM、Embedding）。", "success"
    if result == "probed-one":
        return f"已完成「{service_name}」的{mode_label}。", "success"
    if result == "probed-warn":
        target_label = f"「{service_name}」" if service_name else "内置服务"
        return f"{target_label}{mode_label}已完成，但检测到异常或降级项，请查看下方诊断详情。", "warn"
    if result == "invalid-service":
        return "未识别的监控服务标识。", "error"
    if result == "probe-failed":
        return "探活执行失败，请稍后重试或检查服务日志。", "error"
    return "", "info"


def _parse_optional_log_int(raw: str | None, *, allow_zero: bool = False) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError:
        return None
    low = 0 if allow_zero else 1
    if val < low or val > _MAX_SQLITE_INTEGER:
        return None
    return val


def _parse_logs_query_params(
    params: Mapping[str, str],
    *,
    now_epoch: float,
) -> dict[str, Any]:
    raw_level = (params.get("level") or "").strip().lower()
    level = raw_level if raw_level in VALID_LOG_LEVELS else ""
    raw_component = (params.get("component") or "").strip().lower()
    component = "" if raw_component in ("", "all") else normalize_component(raw_component)
    raw_window = (params.get("window") or "all").strip().lower()
    window = raw_window if raw_window in LOG_WINDOW_SECONDS else "all"
    window_seconds = LOG_WINDOW_SECONDS[window]
    since_epoch = (float(now_epoch) - window_seconds) if window_seconds is not None else None
    q = (params.get("q") or "").strip()[:120]
    seq = _parse_optional_log_int(params.get("seq"))
    batch_id = _parse_optional_log_int(params.get("batch_id"))
    case_id = _parse_optional_log_int(params.get("case_id"))
    reply_id = _parse_optional_log_int(params.get("reply_id"))
    trace_id = (params.get("trace_id") or "").strip()[:64]
    order = "asc" if (params.get("order") or "").strip().lower() == "asc" else "desc"
    page = _parse_positive_page(params.get("page"))
    raw_page_size = _parse_optional_log_int(params.get("page_size"))
    page_size = raw_page_size if raw_page_size in VALID_LOG_PAGE_SIZES else 50
    return {
        "level": level,
        "component": component,
        "window": window,
        "since_epoch": since_epoch,
        "q": q,
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": trace_id,
        "order": order,
        "page": page,
        "page_size": page_size,
    }


def _redirect_logs(result: str, *, deleted: int | None = None) -> RedirectResponse:
    params = [f"result={quote(result, safe='-_')}"]
    if deleted is not None:
        params.append(f"deleted={max(0, int(deleted))}")
    return RedirectResponse(
        f"/dashboard/admin/logs?{'&'.join(params)}",
        status_code=303,
        headers=_SECURITY_HEADERS,
    )


def _logs_notice_from_params(params: Mapping[str, str]) -> tuple[str, str]:
    result = (params.get("result") or "").strip().lower()
    if not result:
        return "", "info"
    deleted = _parse_optional_log_int(params.get("deleted"), allow_zero=True)
    deleted_val = deleted if deleted is not None else 0
    if result == "purged-expired":
        if deleted_val > 0:
            return f"已按留存策略清理 {deleted_val:,} 条过期或超限运行日志。", "success"
        return "当前没有需要清理的过期运行日志。", "info"
    if result == "purged-debug":
        if deleted_val > 0:
            return f"已清空 {deleted_val:,} 条 DEBUG 级别详情日志。", "success"
        return "当前没有 DEBUG 日志需要清理。", "info"
    if result == "invalid-action":
        return "不支持的日志清理操作。", "error"
    if result == "purge-failed":
        return "日志清理执行失败，请稍后重试。", "error"
    return "", "info"


def _active_preset_catalog(request: Request) -> PresetCatalog:
    responder = _responder_from_request(request)
    catalog = getattr(responder, "preset_catalog", None)
    if isinstance(catalog, PresetCatalog):
        return catalog
    corpus_dir = Path(os.environ.get("SUPPORT_CORPUS_DIR", "rag-poc/corpus"))
    dyn_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
    dynamic_dir = Path(dyn_raw) if dyn_raw else None
    eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
    try:
        return PresetCatalog.from_corpus_dirs(eff_static, eff_dynamic)
    except Exception:
        return PresetCatalog([])


def _dynamic_presets_dir(request: Request, store: SupportStore | None) -> Path | None:
    responder = _responder_from_request(request)
    dyn = getattr(responder, "dynamic_presets_dir", None)
    if isinstance(dyn, Path):
        return dyn
    dyn_raw = os.environ.get("SUPPORT_DYNAMIC_PRESETS_DIR", "").strip()
    if dyn_raw:
        return Path(dyn_raw)
    if store is not None:
        return store.db_path.parent / "presets"
    return None


def _resolve_preset_llm_fn(
    request: Request,
    explicit_fn: PresetLlmFn | None,
) -> PresetLlmFn | None:
    if explicit_fn is not None:
        return explicit_fn
    app_router = getattr(request.app.state, "model_router", None)
    if isinstance(app_router, UnifiedModelRouter):
        if app_router.is_slot_ready(SLOT_PRESET_WORKFLOW) or _is_explicit_file_config_active(app_router):
            return make_preset_llm_fn(app_router)
    return None


def _preset_draft_unchanged(
    current: Mapping[str, Any] | None,
    expected: Mapping[str, Any],
) -> bool:
    if current is None or current.get("status") != "draft":
        return False
    if current.get("updated_at_epoch") != expected.get("updated_at_epoch"):
        return False
    return (
        current.get("mode"),
        current.get("target_preset_id"),
        current.get("preset_id"),
        current.get("title"),
        tuple(current.get("aliases") or ()),
        current.get("applicability"),
        current.get("body"),
        str(current.get("revision_note") or ""),
    ) == (
        expected.get("mode"),
        expected.get("target_preset_id"),
        expected.get("preset_id"),
        expected.get("title"),
        tuple(expected.get("aliases") or ()),
        expected.get("applicability"),
        expected.get("body"),
        str(expected.get("revision_note") or ""),
    )


def _auto_scan_preset_draft_sync(
    *,
    store: SupportStore,
    catalog: PresetCatalog,
    question: str,
    staff_reply: str,
    created_by: str,
    source_case_id: int | None = None,
    source_event_seq: int | None = None,
    llm_fn: PresetLlmFn | None = None,
    prompt_catalog: PromptCatalog | None = None,
    policy_catalog: PolicyCatalog | None = None,
) -> None:
    """Background scan evaluating whether a librarian reply should become a 1. preset draft."""
    extra_kwargs = _filter_supported_kwargs(
        maybe_scan_preset_draft,
        {"prompt_catalog": prompt_catalog, "policy_catalog": policy_catalog},
    )
    maybe_scan_preset_draft(
        store=store,
        catalog=catalog,
        question=question,
        staff_reply=staff_reply,
        created_by=created_by,
        source_case_id=source_case_id,
        source_event_seq=source_event_seq,
        llm_fn=llm_fn,
        **extra_kwargs,
    )


def create_dashboard_router(
    *,
    admin_password: str = "",
    librarian_password: str = "",
    public_origin: str = "",
    sso_enabled: bool = False,
    preset_generator_llm_fn: PresetLlmFn | None = None,
    preset_auditor_llm_fn: PresetLlmFn | None = None,
) -> APIRouter:
    """Create role- and permission-protected dashboard routes with Cookie + Basic auth."""
    settings = _DashboardSettings(
        public_origin=_normalize_https_origin(public_origin),
        admin_password=admin_password,
        librarian_password=librarian_password,
        sso_enabled=sso_enabled,
    )
    login_rate_limiter = _LoginRateLimiter()
    sso_rate_limiter = _LoginRateLimiter()
    # The single relay process consumes each challenge before starting network I/O.
    pending_sso: OrderedDict[str, tuple[float, str]] = OrderedDict()
    password_change_rate_limiter = _LoginRateLimiter(max_failures=5)
    staff_feedback_rate_limiter = _LoginRateLimiter(
        max_failures=_STAFF_FEEDBACK_RATE_LIMIT_MAX,
        window_seconds=_STAFF_FEEDBACK_RATE_LIMIT_WINDOW_SECONDS,
    )
    staff_feedback_read_key = os.urandom(32)
    preset_publish_lock = asyncio.Lock()
    templates_lock = asyncio.Lock()
    filters_lock = asyncio.Lock()
    prompts_lock = asyncio.Lock()
    policies_lock = asyncio.Lock()
    router = APIRouter()

    async def _auth(
        request: Request,
        *,
        require_admin: bool = False,
        required_permission: str | None = None,
        any_permissions: tuple[str, ...] = (),
    ) -> tuple[DashboardPrincipal | None, Response | None]:
        return await _authenticate_principal(
            request,
            settings,
            require_admin=require_admin,
            required_permission=required_permission,
            any_permissions=any_permissions,
            rate_limiter=login_rate_limiter,
        )

    async def _auto_scan_authorized(
        *, pipeline: Any, principal: DashboardPrincipal, account_id: str, reader_id: str, epoch: int, **kwargs: Any
    ) -> None:
        store = kwargs["store"]
        async with pipeline.staff_reply_context(account_id, reader_id, epoch) as admitted:
            if admitted is None:
                return
            if not principal.is_admin:
                department = principal.department or ""
                case_id = kwargs.get("source_case_id")
                if case_id is not None and not store.can_access_case(case_id, department):
                    return
            await pipeline.run_staff_action_in_thread(_auto_scan_preset_draft_sync, **kwargs)

    @router.get("/dashboard/static/dashboard.css")
    async def dashboard_stylesheet(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        stylesheet = _find_stylesheet_path()
        if stylesheet is None:
            return _plain_error(404, "not found")
        try:
            content = _load_stylesheet(stylesheet)
        except OSError:
            return _plain_error(404, "not found")
        return Response(content=content, media_type="text/css; charset=utf-8", headers=_SECURITY_HEADERS)

    @router.get("/dashboard/static/fonts/{name}")
    async def dashboard_font(request: Request, name: str) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        media_type = _DASHBOARD_FONT_FILES.get(name)
        versioned = _DASHBOARD_VERSIONED_SERIF_FONT.fullmatch(name) is not None
        if media_type is None and not versioned:
            return _plain_error(404, "not found")
        if versioned:
            media_type = "font/woff2"
        font_path = _find_font_path(name)
        if font_path is None:
            return _plain_error(404, "not found")
        try:
            stat = font_path.stat()
            content = _load_font_cached(str(font_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return _plain_error(404, "not found")
        headers = _FONT_HEADERS if versioned else _FONT_REVALIDATE_HEADERS
        return Response(content=content, media_type=media_type, headers=headers)

    @router.get("/dashboard/static/assets/{name}")
    async def dashboard_asset(request: Request, name: str) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        media_type = _DASHBOARD_ASSET_FILES.get(name)
        if media_type is None:
            return _plain_error(404, "not found")
        asset_path = _find_asset_path(name)
        if asset_path is None:
            return _plain_error(404, "not found")
        try:
            stat = asset_path.stat()
            content = _load_asset_cached(str(asset_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return _plain_error(404, "not found")
        return Response(content=content, media_type=media_type, headers=_FONT_HEADERS)

    @router.post("/dashboard/theme")
    async def switch_theme(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=2048, max_fields=6)
        if form is None:
            return _plain_error(400, "invalid form")
        theme = _normalize_theme(form.get("theme"))
        if request.headers.get("x-requested-with", "").strip().lower() == "fetch":
            resp: Response = Response(status_code=204, headers=_SECURITY_HEADERS)
        else:
            dest = _safe_next_path(form.get("next", ""), default="/dashboard/librarian")
            resp = RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        resp.set_cookie(
            key=_THEME_COOKIE_NAME,
            value=theme,
            max_age=_THEME_TTL_SECONDS,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    @router.api_route("/", methods=["GET", "HEAD"])
    @router.api_route("/dashboard", methods=["GET", "HEAD"])
    @router.api_route("/dashboard/", methods=["GET", "HEAD"])
    async def dashboard_entry(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        return RedirectResponse("/dashboard/login", status_code=303, headers=_SECURITY_HEADERS)

    def _login_form(
        request: Request, store: SupportStore | None, next_path: str, *,
        error: str = "", notice: str = "", status_code: int = 200, retry_after: str = "",
    ) -> Response:
        theme = _theme_from_request(request)
        current_path = _current_path_from_request(request, default="/dashboard/login")
        branding = _site_branding_from_request(request, store)
        return _response(
            render_login_page(
                next_path=next_path or "/dashboard/librarian",
                sso_enabled=sso_enabled,
                error=error,
                notice=notice,
                style_tag=_inline_css_tag(),
                favicon_uri=_FAVICON_DATA_URI,
                font_preload_tag=_font_preload_tag(),
                theme=theme,
                brand_logo_html=_render_brand_logo(40),
                theme_switcher_html=_render_theme_switcher(theme=theme, next_path=current_path),
                script=_THEME_SWITCH_SCRIPT,
                site_name=branding.site_name,
                organization_name=branding.organization_name,
                login_title=branding.login_title,
            ),
            status_code=status_code,
            headers={**_THEME_SECURITY_HEADERS, "Retry-After": retry_after} if retry_after else _THEME_SECURITY_HEADERS,
        )

    @router.get("/dashboard/login")
    async def login_page(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        store = _store_from_request(request)
        raw_next = _safe_next_path(request.query_params.get("next", ""), default="")
        principal = _principal_from_session(request, settings=settings, store=store)
        if principal is not None:
            dest = _clamp_destination_for_principal(raw_next, principal)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        errors = {
            "invalid": "账号或密码错误，或该账号已被停用。",
            "sso-expired": "单点登录请求无效或已过期，请重新登录。",
            "sso-denied": "未找到可用的馆员账号，请联系管理员核对名单、绑定和启用状态。",
            "sso-unavailable": "暂时无法完成单点登录，请稍后重试或使用工作台密码登录。",
            "sso-limited": "单点登录尝试过多，请 5 分钟后重试。",
        }
        notices = {"pw-changed": "密码已修改，请使用新密码重新登录。"}
        return _login_form(
            request, store, raw_next,
            error=errors.get(request.query_params.get("err", "").strip(), ""),
            notice=notices.get(request.query_params.get("notice", "").strip(), ""),
        )

    @router.post("/dashboard/login")
    async def login_submit(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        username = form.get("username", "").strip()
        password = form.get("password", "")
        next_path = _safe_next_path(form.get("next", ""), default="")
        client_ip = _client_ip_from_request(request)
        reservation = login_rate_limiter.reserve_attempt(client_ip=client_ip, username=username)
        if reservation is None:
            log_warning(
                "auth",
                "auth.rate_limited",
                f"后台登录触发限流：账号 {username or 'unknown'}",
                flow_stage="后台鉴权 → 触发限流",
                detail={"username": username or "unknown"},
                store=store,
            )
            return _login_form(
                request, store, next_path, error="登录失败次数过多，请 5 分钟后再试。",
                status_code=429, retry_after=str(max(1, int(login_rate_limiter.window_seconds))),
            )
        verified = await asyncio.to_thread(
            _verify_credentials,
            username,
            password,
            settings=settings,
            store=store,
        )
        raw_token = None
        if verified is not None:
            raw_token = store.create_dashboard_session(
                verified.principal.username,
                verified.principal.role,
                ttl_seconds=_SESSION_TTL_SECONDS,
                expected_password_hash=verified.password_hash,
            )
        if verified is None or raw_token is None:
            login_rate_limiter.record_failure(client_ip=client_ip, username=username, reservation=reservation)
            log_warning(
                "auth",
                "auth.login_failed",
                f"后台登录失败：账号 {username or 'unknown'}",
                flow_stage="后台鉴权 → 登录失败",
                detail={"username": username or "unknown"},
                store=store,
            )
            return _login_form(
                request, store, next_path, error="账号或密码错误，或该账号已被停用。", status_code=401,
            )
        login_rate_limiter.record_success(client_ip=client_ip, username=username, reservation=reservation)
        return _login_success(request, store, verified.principal, raw_token, next_path, method="password")

    def _login_success(
        request: Request, store: SupportStore, principal: DashboardPrincipal, raw_token: str,
        next_path: str, *, method: str,
    ) -> Response:
        if principal.source == "env_admin" and settings.admin_password:
            cookie_val = f"{raw_token}.{_env_session_tag(settings.admin_password, raw_token)}"
        elif principal.source == "env_librarian" and settings.librarian_password:
            cookie_val = f"{raw_token}.{_env_session_tag(settings.librarian_password, raw_token)}"
        else:
            cookie_val = raw_token
        log_info(
            "auth",
            "auth.login_ok",
            f"后台登录成功：{principal.username}（{principal.role}）",
            flow_stage="后台鉴权 → 登录成功",
            detail={"username": principal.username, "role": principal.role, "method": method},
            store=store,
        )
        dest = _clamp_destination_for_principal(next_path, principal)
        resp = RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        if sso_enabled and _SSO_COOKIE_NAME in request.cookies:
            _clear_sso(request, resp)
        if not principal.is_admin and not _awaiting_permissions(principal):
            resp.set_cookie(
                key=_LOGIN_ANNOUNCE_COOKIE_NAME,
                value="1",
                max_age=_LOGIN_ANNOUNCE_TTL_SECONDS,
                path="/dashboard/",
                secure=True,
                httponly=True,
                samesite="lax",
            )
        resp.set_cookie(
            key=_SESSION_COOKIE_NAME,
            value=cookie_val,
            max_age=_SESSION_TTL_SECONDS,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    def _clear_sso(request: Request, resp: Response) -> None:
        pending_sso.pop(hash_session_token(request.cookies[_SSO_COOKIE_NAME]), None)
        resp.delete_cookie(_SSO_COOKIE_NAME, path="/", secure=True, httponly=True, samesite="lax")

    def _sso_service(state: str) -> str:
        return f"{settings.public_origin}{_SSO_CALLBACK}?state={state}"

    @router.get("/dashboard/login/sso")
    async def sso_login(request: Request) -> Response:
        if not sso_enabled or not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        next_path = _safe_next_path(request.query_params.get("next", ""), default="")
        principal = _principal_from_session(request, settings=settings, store=store)
        if principal is not None:
            dest = _clamp_destination_for_principal(next_path, principal)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)

        # Only the challenge goes to CAS; the browser secret and return path stay local.
        secret = generate_session_token()
        state = hash_session_token(secret)
        now = time.monotonic()
        while pending_sso and (len(pending_sso) >= 1024 or next(iter(pending_sso.values()))[0] <= now):
            pending_sso.popitem(last=False)
        pending_sso[state] = (now + _SSO_TTL_SECONDS, next_path)
        resp = RedirectResponse(cas.login_url(_sso_service(state)), status_code=303, headers=_SECURITY_HEADERS)
        resp.set_cookie(
            _SSO_COOKIE_NAME, secret, max_age=_SSO_TTL_SECONDS, path="/", secure=True, httponly=True, samesite="lax",
        )
        return resp

    @router.get(_SSO_CALLBACK)
    async def sso_callback(request: Request) -> Response:
        if not sso_enabled or not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        secret = request.cookies.get(_SSO_COOKIE_NAME, "")
        state = hash_session_token(secret)
        pending = pending_sso.pop(state, None) if request.query_params.getlist("state") == [state] else None
        next_path = pending[1] if pending else ""

        def failed(code: str) -> Response:
            target = f"/dashboard/login?err=sso-{code}"
            if next_path:
                target += f"&next={quote(next_path, safe='/')}"
            resp = RedirectResponse(target, status_code=303, headers=_SECURITY_HEADERS)
            if pending:
                _clear_sso(request, resp)
            return resp

        tickets = request.query_params.getlist("ticket")
        if (not pending or pending[0] <= time.monotonic() or len(tickets) != 1
                or not re.fullmatch(r"[!-~]{1,1024}", tickets[0])):
            return failed("expired")
        store = _store_from_request(request)
        if store is None:
            return failed("unavailable")
        if _principal_from_session(request, settings=settings, store=store) is not None:
            return failed("expired")
        client_ip = _client_ip_from_request(request)
        reservation = sso_rate_limiter.reserve_attempt(client_ip=client_ip, username="")
        if reservation is None:
            return failed("limited")
        try:
            identity = await asyncio.to_thread(cas.validate_ticket, _sso_service(state), tickets[0])
        except cas.CasError:
            result = "unavailable"
        else:
            result = "expired"
            if identity is not None:
                campus_id, email = identity
                session = store.create_dashboard_sso_session(campus_id, email=email, ttl_seconds=_SESSION_TTL_SECONDS)
                if session is not None:
                    sso_rate_limiter.record_success(client_ip=client_ip, username="", reservation=reservation)
                    principal, raw_token = session
                    return _login_success(request, store, principal, raw_token, next_path, method="cas")
                result = "denied"
        sso_rate_limiter.record_failure(client_ip=client_ip, username="", reservation=reservation)
        log_warning(
            "auth", "auth.login_failed", "汕大单点登录失败", flow_stage="后台鉴权 → 登录失败",
            detail={"method": "cas", "reason": result}, store=store,
        )
        return failed(result)

    @router.post("/dashboard/logout")
    async def logout_submit(request: Request) -> Response:
        if not _secure_public_request(request, settings):
            return _plain_error(404, "not found")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        raw_token, _ = _split_session_cookie((request.cookies.get(_SESSION_COOKIE_NAME) or "").strip())
        if store is not None and raw_token:
            store.delete_dashboard_session(raw_token)
        resp = RedirectResponse("/dashboard/login", status_code=303, headers=_SECURITY_HEADERS)
        if sso_enabled and _SSO_COOKIE_NAME in request.cookies:
            _clear_sso(request, resp)
        resp.delete_cookie(key=_SESSION_COOKIE_NAME, path="/dashboard/", secure=True, httponly=True, samesite="lax")
        _clear_login_announce_cookie(resp)
        return resp

    @router.get(_STAFF_DEPARTMENT_PATH)
    async def staff_department_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _awaiting_department(principal):
            return RedirectResponse(_default_home_for_principal(principal, prefer_admin=True), status_code=303, headers=_SECURITY_HEADERS)
        theme = _theme_from_request(request)
        return _response(
            f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>选择所属部门 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
            '<body><div class="login-shell"><main class="login-card">'
            f'{render_staff_department_page(display_name=principal.display_name)}'
            '<form method="post" action="/dashboard/logout">'
            '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
            '</main></div></body></html>'
        )

    @router.post(_STAFF_DEPARTMENT_PATH)
    async def staff_department_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await _read_form(request, max_bytes=4096, max_fields=2)
        department = (form or {}).get("department", "").strip()
        if department not in DEPARTMENT_LABELS:
            theme = _theme_from_request(request)
            return _response(
                f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>选择所属部门 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
                '<body><div class="login-shell"><main class="login-card">'
                f'{render_staff_department_page(display_name=principal.display_name, error="请选择所属部门。")}'
                '<form method="post" action="/dashboard/logout">'
                '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
                '</main></div></body></html>',
                status_code=400,
            )
        updated = await asyncio.to_thread(store.set_dashboard_user_department, principal.username, department)
        if updated is None:
            return _plain_error(409, "department selection is no longer available")
        raw_token = await asyncio.to_thread(
            store.create_dashboard_session, principal.username, principal.role, ttl_seconds=_SESSION_TTL_SECONDS
        )
        if raw_token is None:
            return _plain_error(409, "account is no longer active")
        fresh = DashboardPrincipal(
            username=updated["username"],
            display_name=updated["display_name"],
            role=updated["role"],
            permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS if updated["role"] == "admin" else normalize_permissions(updated["permissions"])),
            source="roster",
            department=updated["department"] or "",
        )
        return _login_success(request, store, fresh, raw_token, "", method="department")

    @router.get(_STAFF_ACCESS_PATH)
    async def staff_access(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if _awaiting_department(principal):
            return RedirectResponse(_STAFF_DEPARTMENT_PATH, status_code=303, headers=_SECURITY_HEADERS)
        if not _awaiting_permissions(principal):
            dest = _default_home_for_principal(principal, prefer_admin=True)
            return RedirectResponse(dest, status_code=303, headers=_SECURITY_HEADERS)
        name = escape_html(principal.display_name)
        theme = _theme_from_request(request)
        return _response(
            f'<!doctype html><html lang="zh-CN" data-theme="{theme}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>等待分配权限 · 馆员工作台</title>{_theme_meta_tags(theme)}{_inline_css_tag()}</head>'
            '<body><div class="login-shell"><main class="login-card">'
            f'<div class="login-brand">{_render_brand_logo(40)}<h1>等待分配权限</h1></div>'
            f'<p class="staff-access-note">{name}，你已通过汕大认证且已选择部门。请联系管理员分配工作台权限。</p>'
            f'<a class="button login-submit" href="{_STAFF_ACCESS_PATH}">刷新权限</a>'
            '<form method="post" action="/dashboard/logout">'
            '<button class="button button--quiet login-submit" type="submit">退出登录</button></form>'
            '</main></div></body></html>'
        )

    def _redirect_account_password(result: str) -> RedirectResponse:
        return RedirectResponse(
            f"/dashboard/account/password?result={quote(result, safe='')}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/account/password")
    async def account_password_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        notice, notice_kind = _ACCOUNT_PASSWORD_NOTICES.get(
            request.query_params.get("result", "").strip().lower(),
            ("", "info"),
        )
        main = _compact_page_head(title="修改密码") + render_account_password_page(
            username=principal.username,
            display_name=principal.display_name,
            role=principal.role,
            can_change_password=(principal.source == "db"),
            source=principal.source,
            notice=notice,
            notice_kind=notice_kind,
        )
        open_counts = (
            _open_case_counts(store, principal)
            if principal.has_permission(PERM_VIEW_WORKBENCH)
            else None
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="account",
                main=main,
                footer="修改密码",
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(
                    request, default="/dashboard/account/password"
                ),
                open_case_counts=open_counts,
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/account/password")
    async def account_password_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if principal.source != "db":
            return _redirect_account_password("env-managed")

        current_password = form.get("current_password", "")
        new_password = form.get("new_password", "")
        confirm_password = form.get("confirm_password", "")

        if not current_password:
            return _redirect_account_password("wrong-current")
        if new_password != confirm_password:
            return _redirect_account_password("mismatch")
        if not valid_password(new_password):
            return _redirect_account_password("invalid")

        client_ip = _client_ip_from_request(request)
        reservation = password_change_rate_limiter.reserve_attempt(
            client_ip=client_ip, username=principal.username
        )
        if reservation is None:
            log_warning(
                "auth",
                "auth.password_change_rate_limited",
                f"修改密码校验触发限流：{principal.username}",
                flow_stage="后台鉴权 → 修改密码限流",
                detail={"username": principal.username, "role": principal.role},
                store=store,
            )
            return _redirect_account_password("rate-limited")

        try:
            outcome = await asyncio.to_thread(
                store.change_dashboard_user_password,
                principal.username,
                current_password,
                new_password,
            )
        except ValueError:
            password_change_rate_limiter.release_attempt(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            return _redirect_account_password("invalid")

        if outcome == "wrong_current":
            password_change_rate_limiter.record_failure(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            log_warning(
                "auth",
                "auth.password_change_failed",
                f"修改密码原密码校验失败：{principal.username}",
                flow_stage="后台鉴权 → 修改密码失败",
                detail={"username": principal.username, "role": principal.role},
                store=store,
            )
            return _redirect_account_password("wrong-current")
        if outcome not in ("ok", "same_password"):
            password_change_rate_limiter.release_attempt(
                client_ip=client_ip, username=principal.username, reservation=reservation
            )
            return _redirect_account_password("not-found")

        password_change_rate_limiter.record_success(
            client_ip=client_ip, username=principal.username, reservation=reservation
        )
        if outcome == "same_password":
            return _redirect_account_password("same")
        log_info(
            "auth",
            "auth.password_changed",
            f"账号已自行修改密码：{principal.username}（{principal.role}）",
            flow_stage="后台鉴权 → 自助修改密码",
            detail={"username": principal.username, "role": principal.role},
            store=store,
        )
        resp = RedirectResponse(
            "/dashboard/login?notice=pw-changed",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )
        resp.delete_cookie(
            key=_SESSION_COOKIE_NAME,
            path="/dashboard/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return resp

    @router.get("/dashboard/notifications/poll")
    async def poll_dashboard_notifications(request: Request) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_VIEW_WORKBENCH,),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        scope = _dashboard_notification_scope(principal)
        if request.headers.get("x-dashboard-notification-scope", scope) != scope:
            return _plain_error(403, "notification scope changed")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        after_values = request.query_params.getlist("after_id")
        if len(after_values) > 1:
            return _plain_error(400, "invalid notification cursor")
        after_id: int | None = None
        if after_values and after_values[0].strip() != "":
            try:
                after_id = int(after_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid notification cursor")
            if after_id < 0 or after_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid notification cursor")

        limit_raw = request.query_params.get("limit", "20").strip()
        try:
            limit = int(limit_raw) if limit_raw else 20
        except ValueError:
            return _plain_error(400, "invalid notification limit")
        limit = max(1, min(50, limit))

        after_mon_values = request.query_params.getlist("after_monitor_id")
        if len(after_mon_values) > 1:
            return _plain_error(400, "invalid monitor cursor")
        after_monitor_id: int | None = None
        if after_mon_values and after_mon_values[0].strip() != "":
            try:
                after_monitor_id = int(after_mon_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid monitor cursor")
            if after_monitor_id < 0 or after_monitor_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid monitor cursor")

        after_inb_values = request.query_params.getlist("after_inbound_id")
        if len(after_inb_values) > 1:
            return _plain_error(400, "invalid inbound cursor")
        after_inbound_id: int | None = None
        if after_inb_values and after_inb_values[0].strip() != "":
            try:
                after_inbound_id = int(after_inb_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid inbound cursor")
            if after_inbound_id < 0 or after_inbound_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbound cursor")

        after_ann_values = request.query_params.getlist("after_announcement_seq")
        if len(after_ann_values) > 1:
            return _plain_error(400, "invalid announcement cursor")
        after_announcement_seq: int | None = None
        if after_ann_values and after_ann_values[0].strip() != "":
            try:
                after_announcement_seq = int(after_ann_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid announcement cursor")
            if after_announcement_seq < 0 or after_announcement_seq > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid announcement cursor")

        after_sfb_values = request.query_params.getlist("after_staff_feedback_id")
        if len(after_sfb_values) > 1:
            return _plain_error(400, "invalid staff feedback cursor")
        after_staff_feedback_id: int | None = None
        if after_sfb_values and after_sfb_values[0].strip() != "":
            try:
                after_staff_feedback_id = int(after_sfb_values[0].strip())
            except ValueError:
                return _plain_error(400, "invalid staff feedback cursor")
            if after_staff_feedback_id < 0 or after_staff_feedback_id > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid staff feedback cursor")

        department = None if principal.is_admin else (principal.department or "")
        if department is None:
            payload = await asyncio.to_thread(store.poll_manual_reply_notifications, after_id=after_id, limit=limit)
        else:
            payload = await asyncio.to_thread(store.poll_department_notifications, department, after_id=after_id, limit=limit)
        mon_payload = await asyncio.to_thread(
            store.poll_service_down_notifications,
            after_check_id=after_monitor_id,
        )
        inb_payload = await asyncio.to_thread(
            store.poll_inbound_message_notifications, department=department,
            after_seq=after_inbound_id, limit=limit,
        )
        ann_payload = await asyncio.to_thread(
            store.poll_announcement_notifications,
            after_seq=after_announcement_seq,
            limit=limit,
            exclude_operator=principal.username,
            reader_username=principal.username,
        )
        payload["monitor_latest_id"] = mon_payload["latest_check_id"]
        payload["monitor_has_more"] = mon_payload["has_more"]
        payload["monitor_alerts"] = mon_payload["items"]
        payload["inbound_latest_id"] = inb_payload["latest_seq"]
        payload["inbound_has_more"] = inb_payload["has_more"]
        payload["inbound_items"] = inb_payload["items"]
        payload["announcement_latest_seq"] = ann_payload["latest_seq"]
        payload["announcement_has_more"] = ann_payload["has_more"]
        payload["announcement_items"] = ann_payload["items"]
        payload["announcement_unread_count"] = ann_payload["unread_count"]
        payload["announcement_total_count"] = ann_payload["total_count"]
        payload["announcement_latest_id"] = ann_payload["latest_id"]
        payload["announcement_latest_title"] = ann_payload["latest_title"]
        if principal.is_admin:
            sfb_payload = await asyncio.to_thread(
                store.poll_staff_feedback_notifications,
                after_id=after_staff_feedback_id,
                limit=limit,
                exclude_submitter=principal.username,
            )
            payload["staff_feedback_latest_id"] = sfb_payload["latest_id"]
            payload["staff_feedback_has_more"] = sfb_payload["has_more"]
            payload["staff_feedback_items"] = sfb_payload["items"]
            payload["staff_feedback_open_count"] = sfb_payload["open_count"]
        else:
            payload.update(await asyncio.to_thread(store.staff_feedback_updates, principal.username))
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/staff-feedback/updates")
    async def staff_feedback_updates(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        scope = _dashboard_notification_scope(principal, feedback_only=True)
        if request.headers.get("x-dashboard-notification-scope", scope) != scope:
            return _plain_error(403, "notification scope changed")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        updates = await asyncio.to_thread(store.staff_feedback_updates, principal.username)
        return JSONResponse(updates, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian")
    async def librarian_dashboard(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if before is not None and active_view not in ("all", "inbox"):
            active_view = "inbox"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, explicit_page_size = _page_size_from_request(request)
        raw_queue_pages = {key: request.query_params.get(key) for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
        queue_pages = {
            key: _parse_positive_page(raw, maximum=_MAX_SQLITE_INTEGER)
            for key, raw in raw_queue_pages.items()
        }
        explicit_queue_pages = frozenset(key for key, raw in raw_queue_pages.items() if raw and raw.strip())
        focus_case: int | None = None
        raw_focus_case = (request.query_params.get("focus_case") or "").strip()
        if raw_focus_case:
            try:
                parsed_focus = int(raw_focus_case)
            except ValueError:
                parsed_focus = 0
            if 1 <= parsed_focus <= _MAX_SQLITE_INTEGER:
                focus_case = parsed_focus
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        result = request.query_params.get("result", "").strip().lower()
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            await asyncio.to_thread(
                _librarian_dashboard,
                pipeline,
                store,
                principal=principal,
                before=before,
                page_size=page_size,
                **queue_pages,
                explicit_queue_pages=explicit_queue_pages,
                focus_case=focus_case,
                inbox_page=inbox_page,
                inbox_through_seq=inbox_through_seq,
                active_view=active_view,
                show_closed=show_closed,
                inbox_filter=inbox_filter,
                result=result,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/librarian"),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
                quick_templates=_inbox_quick_templates(request, store) if principal.has_permission(PERM_REPLY_READER) else (),
            ),
            headers=_LIBRARIAN_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        if explicit_page_size:
            resp.delete_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                path="/dashboard",
                secure=True,
                httponly=True,
                samesite="lax",
            )
            resp.set_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                str(page_size),
                max_age=365 * 24 * 3600,
                httponly=True,
                secure=True,
                samesite="lax",
                path="/dashboard/",
            )
        return resp

    @router.post("/dashboard/librarian/chat")
    async def librarian_chat(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_VIEW_WORKBENCH)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "invalid origin")
        form = await _read_form_multidict(request, max_fields=7)
        if not form or form.keys() - {"question", "history"} or len(form.get("question", ())) != 1:
            return _plain_error(400, "invalid chat request")
        question = form["question"][0].strip()
        turns = form.get("history", [])
        if len(turns) % 2 or any(not text.strip() or len(text) > 1000 for text in (question, *turns)):
            return _plain_error(400, "invalid chat message")
        responder = _responder_from_request(request)
        if responder is None:
            return _plain_error(503, "chat unavailable")
        history = list(zip(turns[::2], turns[1::2]))
        try:
            answer = await responder.answer_staff_chat(question, history)
        except RuntimeError:
            return _plain_error(503, "chat unavailable")
        return JSONResponse({"answer": answer}, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/inbox/{event_seq}/history")
    async def librarian_inbox_history(request: Request, event_seq: int) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return JSONResponse(
                {"error": "invalid_event_seq"},
                status_code=400,
                headers=_SECURITY_HEADERS,
            )
        can_ignore = principal.has_permission(PERM_CLOSE_CASE)
        raw_history = await asyncio.to_thread(
            store.get_inbox_message_history, event_seq,
            department=None if principal.is_admin else (principal.department or ""),
            include_actions=can_ignore,
            scope="session" if request.query_params.get("scope") == "session" else "topic",
        )
        if raw_history is None:
            return JSONResponse(
                {"error": "not_found"},
                status_code=404,
                headers=_SECURITY_HEADERS,
            )
        return JSONResponse(
            format_inbox_history_payload(
                raw_history,
                can_reply=principal.has_permission(PERM_REPLY_READER),
                can_draft_preset=principal.has_permission(PERM_DRAFT_PRESET),
                can_ignore=can_ignore,
            ),
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/librarian/reply-updates")
    async def librarian_reply_updates(
        request: Request, event_seq: int, after_seq: int, case_id: int | None = None,
    ) -> Response:
        principal, error = await _auth(request, required_permission=PERM_VIEW_WORKBENCH)
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not principal.has_permission(PERM_REPLY_READER):
            return _plain_error(403, "permission denied")
        if (not 0 <= event_seq <= _MAX_SQLITE_INTEGER or not 0 <= after_seq <= _MAX_SQLITE_INTEGER
                or (case_id is not None and not 0 < case_id <= _MAX_SQLITE_INTEGER)
                or (not event_seq and not case_id)):
            return _plain_error(400, "invalid cursor")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        can_ignore = principal.has_permission(PERM_CLOSE_CASE)
        updates = await asyncio.to_thread(
            store.get_reply_updates, event_seq, after_seq, case_id=case_id,
            department=None if principal.is_admin else (principal.department or ""), include_actions=can_ignore,
        )
        if updates is None:
            return _plain_error(404, "not found")
        if not updates:
            return Response(status_code=204, headers=_SECURITY_HEADERS)
        payload = format_inbox_history_payload(updates, can_reply=True, can_ignore=can_ignore)
        return JSONResponse({"anchor": updates["seq"], "items": payload["items"]}, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/inbox-fragment")
    async def librarian_inbox_fragment(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if active_view not in _VALID_LIBRARIAN_VIEWS:
            active_view = "all"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, _ = _page_size_from_request(request)
        queue_pages = {
            key: _parse_positive_page(request.query_params.get(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        }
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        fragment = await asyncio.to_thread(
            render_inbox,
            store,
            before=before,
            page=inbox_page,
            through_seq=inbox_through_seq,
            page_size=page_size,
            **queue_pages,
            can_reply=principal.has_permission(PERM_REPLY_READER),
            can_ignore=principal.has_permission(PERM_CLOSE_CASE),
            active_view=active_view,
            show_closed=show_closed,
            inbox_filter=inbox_filter,
            department=None if principal.is_admin else (principal.department or ""),
        )
        return _response(fragment, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/librarian/lists-fragment")
    async def librarian_lists_fragment(request: Request) -> Response:
        principal, error = await _auth(
            request,
            required_permission=PERM_VIEW_WORKBENCH,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        before_values = request.query_params.getlist("before")
        if len(before_values) > 1:
            return _plain_error(400, "invalid inbox cursor")
        before = None
        if before_values:
            try:
                before = int(before_values[0])
            except ValueError:
                return _plain_error(400, "invalid inbox cursor")
            if before < 1 or before > _MAX_SQLITE_INTEGER:
                return _plain_error(400, "invalid inbox cursor")

        active_view = request.query_params.get("view", "all").strip().lower()
        if active_view not in _VALID_LIBRARIAN_VIEWS:
            active_view = "all"
        show_closed = request.query_params.get("show", "").strip().lower() == "all"
        inbox_filter = normalize_inbox_filter(request.query_params.get("inbox_filter"))
        page_size, explicit_page_size = _page_size_from_request(request)
        queue_pages = {
            key: _parse_positive_page(request.query_params.get(key), maximum=_MAX_SQLITE_INTEGER)
            for key in _LIBRARIAN_QUEUE_PAGE_KEYS
        }
        inbox_page, inbox_through_seq = _parse_inbox_page(request.query_params.get("inbox_page"))
        only = request.query_params.get("only", "").strip().lower()

        can_reply = principal.has_permission(PERM_REPLY_READER)
        can_close = principal.has_permission(PERM_CLOSE_CASE)
        can_draft = principal.has_permission(PERM_DRAFT_PRESET)
        department = None if principal.is_admin else (principal.department or "")

        def _build_payload() -> dict[str, Any]:
            queue_html = ""
            urgent_html = ""
            inbox_html = ""
            open_total: int | None = None
            render_pages = queue_pages
            if only != "inbox":
                analytics = store.dashboard_librarian_analytics(
                    include_closed=show_closed, department=department, page_size=page_size, **queue_pages,
                )
                render_pages = {key: analytics[key] for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
                open_counts = analytics.get("open_counts") if isinstance(analytics.get("open_counts"), Mapping) else {}
                try:
                    open_total = max(0, int(open_counts.get("total", 0)))
                except (TypeError, ValueError):
                    open_total = 0
                queue_html = render_librarian_queue_panel(
                    analytics,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    page_size=page_size,
                    **render_pages,
                    inbox_page=inbox_page,
                    can_reply=can_reply,
                    can_close=can_close,
                    can_draft_preset=can_draft,
                    department=department,
                )
                urgent_html = render_librarian_emergency_banners(
                    analytics,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    page_size=page_size,
                    **render_pages,
                    inbox_page=inbox_page,
                    can_reply=can_reply,
                    can_close=can_close,
                    can_draft_preset=can_draft,
                    department=department,
                )
            if only != "queue":
                inbox_html = render_inbox(
                    store,
                    before=before,
                    page=inbox_page,
                    through_seq=inbox_through_seq,
                    page_size=page_size,
                    **render_pages,
                    can_reply=can_reply,
                    can_ignore=can_close,
                    active_view=active_view,
                    show_closed=show_closed,
                    inbox_filter=inbox_filter,
                    department=department,
                )
            return {
                "page_size": page_size,
                **render_pages,
                "queue_html": queue_html,
                "urgent_html": urgent_html,
                "inbox_html": inbox_html,
                "open_total": open_total,
            }

        payload = await asyncio.to_thread(_build_payload)
        resp = JSONResponse(payload, headers=_SECURITY_HEADERS)
        if explicit_page_size:
            resp.delete_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                path="/dashboard",
                secure=True,
                httponly=True,
                samesite="lax",
            )
            resp.set_cookie(
                _PAGE_SIZE_COOKIE_NAME,
                str(page_size),
                max_age=365 * 24 * 3600,
                httponly=True,
                secure=True,
                samesite="lax",
                path="/dashboard/",
            )
        return resp

    @router.get("/dashboard/media/{attachment_id}")
    async def serve_dashboard_media(request: Request, attachment_id: int) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_VIEW_WORKBENCH,),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if attachment_id < 1 or attachment_id > _MAX_SQLITE_INTEGER:
            return _plain_error(404, "not found")
        if not principal.is_admin and not store.can_access_attachment(attachment_id, principal.department or ""):
            return _plain_error(404, "not found")
        att = await asyncio.to_thread(store.get_media_attachment, attachment_id)
        if att is None or str(att.get("fetch_status") or "").strip().lower() != "ready":
            return _plain_error(404, "not found")
        storage_name = str(att.get("storage_name") or "").strip()
        mime_type = str(att.get("mime_type") or "").strip().lower()
        if not storage_name or not is_safe_storage_name(storage_name):
            return _plain_error(404, "not found")
        if mime_type not in ALLOWED_INBOUND_IMAGE_MIMES:
            return _plain_error(404, "not found")
        media_store = getattr(store, "media_store", None)
        if media_store is None or not hasattr(media_store, "read_bytes"):
            return _plain_error(404, "not found")
        raw = await asyncio.to_thread(
            media_store.read_bytes, storage_name, retained_names=(storage_name,),
        )
        if raw is None:
            return _plain_error(404, "not found")
        detected = detect_image_mime(raw)
        if detected is None or detected[0] not in ALLOWED_INBOUND_IMAGE_MIMES:
            return _plain_error(404, "not found")
        if not principal.is_admin and not store.can_access_attachment(attachment_id, principal.department or ""):
            return _plain_error(404, "not found")
        return Response(
            content=raw,
            media_type=detected[0],
            headers={
                **_SECURITY_HEADERS,
                "Cache-Control": "private, no-store",
                "Content-Disposition": "inline",
            },
        )

    @router.post("/dashboard/librarian/cases/{case_id}/reply")
    async def reply_case_from_dashboard(
        request: Request,
        case_id: int,
        background_tasks: BackgroundTasks,
    ) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_REPLY_READER,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, image_uploads, parse_status = await _parse_librarian_reply_submission(request)
        if parse_status not in (200, 413):
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(fields, request.query_params)
        wants_json = "application/json" in (request.headers.get("accept") or "").lower()

        def _reply_result(code: str, *, message_override: str = "") -> Response:
            return _librarian_reply_response(
                code,
                wants_json=wants_json,
                redir_kw=redir_kw,
                message_override=message_override,
            )

        if parse_status == 413:
            return _reply_result("image-too-large")
        reader_event_snapshot = _reply_reader_event_snapshot(fields)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER or reader_event_snapshot == -1:
            return _reply_result("invalid")

        reply_text = (fields.get("reply_text") or "").strip()
        has_text = bool(reply_text)
        has_images = bool(image_uploads)
        if not has_text and not has_images:
            return _reply_result("invalid")
        if has_text and not _valid_reply_text(reply_text):
            return _reply_result("invalid")
        if len(image_uploads) > _MAX_REPLY_IMAGES:
            return _reply_result("too-many-images")

        for _img_name, img_bytes in image_uploads:
            try:
                validate_image_bytes(
                    img_bytes,
                    max_bytes=MAX_IMAGE_BYTES,
                    outbound_wechat_only=True,
                )
            except MediaValidationError as exc:
                if str(exc) == "image_too_large":
                    return _reply_result("image-too-large")
                return _reply_result("image-invalid")

        if epoch is None:
            return _reply_result("not-found")
        target = store.get_staff_case_target(case_id)
        if target is None:
            return _reply_result("not-found")

        needed_quota = (1 if has_text else 0) + len(image_uploads)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _reply_result("not-found")
            target = store.get_staff_case_target(case_id)
            if target is None:
                return _reply_result("not-found")
            if not principal.is_admin and not store.can_access_case(case_id, principal.department or ""):
                return _plain_error(404, "not found")
            if reader_event_snapshot is None:
                return _reply_result("reply-stale")
            if reader_event_snapshot > store.latest_reader_event_seq(target["account_id"], target["reader_id"]):
                return _reply_result("invalid")
            quota = store.get_reader_reply_quota(target["account_id"], target["reader_id"])
            if not quota.get("can_reply"):
                return _reply_result("quota-blocked")
            remaining = int(
                quota.get(
                    "remaining_quota",
                    max(0, int(quota.get("quota_limit", 5)) - int(quota.get("sent_in_window", 0))),
                )
            )
            if remaining < needed_quota:
                return _reply_result(
                    "quota-insufficient",
                    message_override=f"本次回复需要消耗 {needed_quota} 条回复额度，当前仅剩 {remaining} 条，请减少图片数量或分开发送。",
                )

            delivery = await pipeline.deliver_staff_multimodal_reply(
                account_id=target["account_id"], reader_id=target["reader_id"],
                trigger_ref_id=case_id, text=reply_text, images=image_uploads,
                operator_username=principal.username, trigger_kind="staff_case_reply", case_id=case_id,
                expected_department=None if principal.is_admin else (principal.department or ""),
                reader_event_snapshot=reader_event_snapshot,
            )
            if not delivery.get("ok"):
                return _librarian_delivery_error(delivery, _reply_result)
            success_code = _librarian_reply_success_code(store, case_id)

        if has_text and principal.has_permission(PERM_DRAFT_PRESET):
            catalog = _active_preset_catalog(request)
            question = target["latest_message"] or target["summary"]
            background_tasks.add_task(
                _auto_scan_authorized,
                pipeline=pipeline,
                epoch=admitted_epoch,
                principal=principal,
                account_id=target["account_id"],
                reader_id=target["reader_id"],
                store=store,
                catalog=catalog,
                question=question,
                staff_reply=reply_text,
                created_by=principal.username,
                source_case_id=case_id,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                prompt_catalog=_active_prompt_catalog(request, store),
                policy_catalog=_active_policy_catalog(request, store),
            )
        ok_msg = ""
        if success_code == "replied" and wants_json and has_images and not has_text:
            ok_msg = (
                f"已发送 {len(image_uploads)} 张微信图片回复，工单已标记为「已处理」。"
                if len(image_uploads) > 1
                else "微信图片回复已发送，工单已标记为「已处理」。"
            )
        return _reply_result(success_code, message_override=ok_msg)

    @router.post("/dashboard/librarian/cases/{case_id}/draft-preset")
    async def draft_preset_from_case(request: Request, case_id: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_DRAFT_PRESET,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_staff_case_target(case_id)
        if target is None or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)

        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and not store.can_access_case(case_id, principal.department or ""):
                return _plain_error(404, "not found")
            staff_reply = await asyncio.to_thread(store.get_latest_confirmed_staff_reply, case_id)
            if not staff_reply:
                return _redirect_librarian("invalid", **redir_kw)

            catalog = _active_preset_catalog(request)
            question = target["latest_message"] or target["summary"]
            proposal_extra = _filter_supported_kwargs(
                generate_preset_proposal,
                {
                    "prompt_catalog": _active_prompt_catalog(request, store),
                    "policy_catalog": _active_policy_catalog(request, store),
                },
            )
            proposal = await asyncio.to_thread(
                generate_preset_proposal,
                question=question,
                staff_reply=staff_reply,
                catalog=catalog,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **proposal_extra,
            )
            store.create_preset_draft(
                source_case_id=case_id,
                source_question=question,
                staff_reply=staff_reply,
                mode=proposal.mode,
                target_preset_id=proposal.target_preset_id,
                preset_id=proposal.preset_id,
                title=proposal.title,
                aliases=proposal.aliases,
                applicability=proposal.applicability,
                body=proposal.body,
                ai_generation_note=proposal.note,
                created_by=principal.username,
            )
        return _redirect_librarian("draft-created", **redir_kw)

    def _request_history_epoch(request: Request) -> int | None:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        return pipeline.staff_reply_epoch() if pipeline is not None else None

    @router.post("/dashboard/admin/triage/{run_id}/feedback")
    async def save_triage_feedback(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")

        expected_route = form.get("expected_route", "").strip()
        note = form.get("note", "").strip()
        if expected_route not in _VALID_TRIAGE_FEEDBACK_ROUTES or len(note) > _MAX_NOTE_LENGTH:
            return _redirect_admin("invalid")
        saved = store.apply_to_history(
            epoch, store.upsert_triage_feedback, run_id=run_id,
            expected_route=expected_route,
            note=note,
            operator_username=principal.username,
        )
        if saved is None:
            return _redirect_admin("not-found")
        if saved.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin("triage-saved")

    @router.post("/dashboard/admin/triage/{run_id}/draft-preset")
    async def draft_preset_from_triage(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")

        run = store.apply_to_history(epoch, store.get_triage_run, run_id)
        if run is None:
            return _redirect_admin("not-found")
        question = str(run.get("reader_text") or "").strip()
        if not question:
            return _redirect_admin("invalid")
        staff_reply = str(run.get("reply_preview") or "").strip() or "（请管理员补充标准回复正文）"
        catalog = _active_preset_catalog(request)
        proposal_extra = _filter_supported_kwargs(
            generate_preset_proposal,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        proposal = await asyncio.to_thread(
            generate_preset_proposal,
            question=question,
            staff_reply=staff_reply,
            catalog=catalog,
            llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
            **proposal_extra,
        )
        draft = store.apply_to_history(
            epoch, store.create_preset_draft,
            source_case_id=run.get("staff_case_id"),
            source_question=question,
            staff_reply=staff_reply,
            mode=proposal.mode,
            target_preset_id=proposal.target_preset_id,
            preset_id=proposal.preset_id,
            title=proposal.title,
            aliases=proposal.aliases,
            applicability=proposal.applicability,
            body=proposal.body,
            ai_generation_note=proposal.note,
            created_by=principal.username,
        )
        if draft is None:
            return _redirect_admin("not-found")
        return _redirect_presets("saved", tab="draft")

    @router.post("/dashboard/admin/triage/{run_id}/to-feedback")
    async def convert_triage_to_feedback(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        converted = await asyncio.to_thread(
            store.apply_to_history, epoch, store.convert_triage_run_to_feedback,
            run_id,
            operator_username=principal.username,
        )
        if converted is None:
            return _redirect_admin("not-found")
        if converted.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin(
            "triage-already-feedback" if converted.get("already_existed") else "triage-to-feedback"
        )

    @router.post("/dashboard/admin/triage/{run_id}/to-staff")
    async def escalate_triage_to_staff(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        escalated = await asyncio.to_thread(
            store.apply_to_history, epoch, store.escalate_triage_run_to_staff_case,
            run_id,
            operator_username=principal.username,
        )
        if escalated is None:
            return _redirect_admin("not-found")
        if escalated.get("revoked_rule_id") is not None:
            responder = _responder_from_request(request)
            if responder is not None and hasattr(responder, "reload_learned_rules"):
                await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin(
            "triage-already-staff" if escalated.get("already_existed") else "triage-to-staff"
        )

    @router.post("/dashboard/admin/triage/{run_id}/learn-rule")
    async def learn_rule_from_triage(request: Request, run_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "admin access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if run_id < 1 or run_id > _MAX_SQLITE_INTEGER:
            return _redirect_admin("invalid")
        run = await asyncio.to_thread(store.apply_to_history, epoch, store.get_triage_run, run_id)
        if run is None:
            return _redirect_admin("not-found")

        raw_target = form.get("target", "").strip()
        pattern = form.get("pattern", "").strip()
        if not raw_target or not pattern:
            return _redirect_admin("invalid")
        try:
            target_kind, target_id = parse_target_key(raw_target)
        except ValueError:
            return _redirect_admin("invalid")
        if target_kind not in VALID_LEARNED_TARGET_KINDS or target_kind == "onsite":
            return _redirect_admin("invalid")

        catalog = _active_preset_catalog(request)
        if target_kind == "preset" and catalog.get_by_id(target_id) is None:
            return _redirect_admin("invalid")

        responder = _responder_from_request(request)
        pipeline = getattr(request.app.state, "support_pipeline", None)
        gray_kw = str(
            getattr(responder, "gray_enroll_keyword", "")
            or getattr(pipeline, "gray_enroll_keyword", "")
            or ""
        ).strip()
        alias_owners = build_preset_alias_owner_map(catalog)
        extra_guard_kwargs = _filter_supported_kwargs(
            validate_exact_candidate,
            {"policy_catalog": _active_policy_catalog(request, store)},
        )
        ok, block_reason, _ = validate_exact_candidate(
            pattern,
            target_kind=target_kind,
            target_id=target_id,
            existing_preset_aliases=alias_owners,
            gray_enroll_keyword=gray_kw,
            filter_rule_catalog=_active_filter_rule_catalog(request, store),
            **extra_guard_kwargs,
        )
        if not ok:
            return _redirect_admin("triage-learn-blocked", reason=block_reason)

        route_map = {
            "preset": "tier1_preset",
            "greeting": "greeting",
            "vague_complaint": "vague_complaint",
            "unknown": "unknown",
            "invalid": "false_alarm",
        }
        mapped_route = route_map.get(target_kind, "ok")
        existing_fb = run.get("audit_feedback") if isinstance(run.get("audit_feedback"), Mapping) else None
        existing_note = str(existing_fb.get("note") or "").strip() if existing_fb else ""

        def learn() -> dict[str, Any] | None:
            store.create_manual_learned_rule(
                target_kind=target_kind, target_id=target_id, match_type="exact",
                pattern=pattern, operator_username=principal.username,
            )
            return store.upsert_triage_feedback(
                run_id=run_id, expected_route=mapped_route, note=existing_note,
                operator_username=principal.username,
            )

        try:
            if await asyncio.to_thread(store.apply_to_history, epoch, learn) is None:
                return _redirect_admin("not-found")
        except ValueError as exc:
            if "duplicate_pattern" in str(exc):
                return _redirect_admin("triage-rule-conflict")
            return _redirect_admin("invalid")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_admin("triage-rule-learned")

    @router.post("/dashboard/librarian/inbox/{event_seq}/reply")
    async def reply_inbox_from_dashboard(
        request: Request,
        event_seq: int,
        background_tasks: BackgroundTasks,
    ) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_REPLY_READER,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, image_uploads, parse_status = await _parse_librarian_reply_submission(request)
        if parse_status not in (200, 413):
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(fields, request.query_params)
        wants_json = "application/json" in (request.headers.get("accept") or "").lower()

        def _reply_result(code: str, *, message_override: str = "") -> Response:
            return _librarian_reply_response(
                code,
                wants_json=wants_json,
                redir_kw=redir_kw,
                message_override=message_override,
            )

        if parse_status == 413:
            return _reply_result("image-too-large")
        batch_seqs = _inbox_batch_seqs(fields)
        reader_event_snapshot = _reply_reader_event_snapshot(fields)
        if reader_event_snapshot is None:
            reader_event_snapshot = event_seq
        if (event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER or batch_seqs == ()
                or reader_event_snapshot < event_seq):
            return _reply_result("invalid")

        reply_text = (fields.get("reply_text") or "").strip()
        has_text = bool(reply_text)
        has_images = bool(image_uploads)
        if not has_text and not has_images:
            return _reply_result("invalid")
        if has_text and not _valid_reply_text(reply_text):
            return _reply_result("invalid")
        if len(image_uploads) > _MAX_REPLY_IMAGES:
            return _reply_result("too-many-images")

        for _img_name, img_bytes in image_uploads:
            try:
                validate_image_bytes(
                    img_bytes,
                    max_bytes=MAX_IMAGE_BYTES,
                    outbound_wechat_only=True,
                )
            except MediaValidationError as exc:
                if str(exc) == "image_too_large":
                    return _reply_result("image-too-large")
                return _reply_result("image-invalid")

        if epoch is None:
            return _reply_result("not-found")
        target = store.get_inbox_event_target(
            event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
        )
        if target is None:
            return _reply_result("not-found")

        needed_quota = (1 if has_text else 0) + len(image_uploads)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _reply_result("not-found")
            target = store.get_inbox_event_target(
                event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
            )
            if target is None:
                return _reply_result("not-found")
            quota = store.get_reader_reply_quota(target["account_id"], target["reader_id"])
            if not quota.get("can_reply"):
                return _reply_result("quota-blocked")
            remaining = int(
                quota.get(
                    "remaining_quota",
                    max(0, int(quota.get("quota_limit", 5)) - int(quota.get("sent_in_window", 0))),
                )
            )
            if remaining < needed_quota:
                return _reply_result(
                    "quota-insufficient",
                    message_override=f"本次回复需要消耗 {needed_quota} 条回复额度，当前仅剩 {remaining} 条，请减少图片数量或分开发送。",
                )

            delivery = await pipeline.deliver_staff_multimodal_reply(
                account_id=target["account_id"], reader_id=target["reader_id"],
                trigger_ref_id=event_seq, text=reply_text, images=image_uploads,
                operator_username=principal.username, trigger_kind="staff_dashboard_reply",
                seq=event_seq, batch_seqs=batch_seqs, reader_event_snapshot=reader_event_snapshot,
            )
            if not delivery.get("ok"):
                if delivery.get("errmsg") == "stale_reply_context" and not delivery.get("sent_count"):
                    return _reply_result("not-found")
                return _librarian_delivery_error(delivery, _reply_result)

        will_scan_preset = (
            has_text
            and principal.has_permission(PERM_DRAFT_PRESET)
            and str(target.get("filter_category") or "").strip().lower() != "gray_enroll"
        )
        if will_scan_preset:
            catalog = _active_preset_catalog(request)
            question = str(target.get("content") or "")
            preset_source_case_id = (
                target["staff_case_id"] if principal.is_admin or target["department"] == principal.department else None
            )
            background_tasks.add_task(
                _auto_scan_authorized,
                pipeline=pipeline,
                epoch=admitted_epoch,
                principal=principal,
                account_id=target["account_id"],
                reader_id=target["reader_id"],
                store=store,
                catalog=catalog,
                question=question,
                staff_reply=reply_text,
                created_by=principal.username,
                source_case_id=preset_source_case_id,
                source_event_seq=event_seq,
                llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                prompt_catalog=_active_prompt_catalog(request, store),
                policy_catalog=_active_policy_catalog(request, store),
            )
        ok_msg = ""
        if has_images and not has_text:
            ok_msg = (
                f"已发送 {len(image_uploads)} 张微信图片回复。"
                if len(image_uploads) > 1
                else "微信图片回复已发送。"
            )
        elif will_scan_preset:
            ok_msg = "微信回复已发送，系统将自动检查是否可整理为常用模板。"
        return _reply_result("replied", message_override=ok_msg)

    @router.post("/dashboard/librarian/inbox/{event_seq}/shadow/{reply_id}/send")
    async def send_shadow_reply_from_dashboard(
        request: Request,
        event_seq: int,
        reply_id: int,
    ) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_REPLY_READER,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        batch_seqs = _inbox_batch_seqs(form)
        if (
            event_seq < 1
            or event_seq > _MAX_SQLITE_INTEGER
            or reply_id < 1
            or reply_id > _MAX_SQLITE_INTEGER
            or batch_seqs == ()
            or form.get("confirm", "").strip() != "yes"
        ):
            return _redirect_librarian("invalid", **redir_kw)

        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_shadow_reply_target(event_seq, reply_id, batch_seqs=batch_seqs)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)

        expected_department = None if principal.is_admin else (principal.department or "")
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted_epoch:
            if admitted_epoch is None:
                return _redirect_librarian("not-found", **redir_kw)
            fresh = store.get_inbox_shadow_reply_target(event_seq, reply_id, batch_seqs=batch_seqs)
            if fresh is None:
                return _redirect_librarian("not-found", **redir_kw)
            if fresh["status"] == "sent":
                return _redirect_librarian("shadow-already-sent", **redir_kw)
            if fresh["status"] != "shadow":
                return _redirect_librarian("not-found", **redir_kw)
            case_id = fresh["staff_case_id"]
            if fresh["trigger_kind"] == "campus_clarify" and expected_department is not None:
                if case_id is None or not store.can_access_case(case_id, expected_department):
                    return _plain_error(403, "permission denied")

            content = str(fresh["content"] or "").strip()
            if not content:
                return _redirect_librarian("invalid", **redir_kw)

            quota = store.get_reader_reply_quota(fresh["account_id"], fresh["reader_id"])
            if not quota.get("can_reply"):
                return _redirect_librarian("quota-blocked", **redir_kw)

            delivery = await pipeline.deliver_shadow_reply(
                reply_id=reply_id,
                account_id=fresh["account_id"],
                reader_id=fresh["reader_id"],
                trigger_kind=fresh["trigger_kind"],
                content=content,
                operator_username=principal.username,
                seq=event_seq,
                batch_id=fresh["batch_id"],
                case_id=case_id,
                expected_department=expected_department,
                batch_seqs=batch_seqs,
            )
            if not delivery.get("ok"):
                if delivery.get("status") == "permission_denied":
                    return _plain_error(403, "permission denied")
                if delivery.get("status") == "missing":
                    return _redirect_librarian("not-found", **redir_kw)
                if delivery.get("status") == "stale_reply_context":
                    return _redirect_librarian("shadow-stale", **redir_kw)
                code = "send-unknown" if delivery.get("status") == "unknown" else "send-failed"
                return _redirect_librarian(code, **redir_kw)
            if batch_seqs is None:
                store.clear_inbox_event_ignored(event_seq)

        return _redirect_librarian("shadow-sent", **redir_kw)

    async def _transfer(request: Request, identifier: int, *, inbox: bool) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(request, required_permission=PERM_CLOSE_CASE)
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        batch_seqs = _inbox_batch_seqs(form) if inbox else None
        destination = form.get("target_department", "").strip()
        reason = form.get("reason", "").strip()
        source = form.get("expected_department", "").strip()
        try:
            expected_version = int(form.get("expected_version", ""))
        except ValueError:
            return _redirect_librarian("invalid", **redir_kw)
        if (identifier < 1 or identifier > _MAX_SQLITE_INTEGER or destination not in DEPARTMENT_LABELS
            or source not in DEPARTMENT_LABELS or not 0 <= expected_version <= _MAX_SQLITE_INTEGER
            or not _valid_resolution_note(reason) or batch_seqs == ()):
            return _redirect_librarian("invalid", **redir_kw)
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_event_target(identifier, batch_seqs=batch_seqs) if inbox else store.get_staff_case_target(identifier)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            target = store.get_inbox_event_target(identifier, batch_seqs=batch_seqs) if inbox else store.get_staff_case_target(identifier)
            if target is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not inbox and target.get("department") != source:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and (not principal.department or principal.department != source):
                return _plain_error(404, "not found")
            if inbox and not principal.is_admin and not store.can_access_inbox_event(identifier, principal.department or "", write=True):
                return _plain_error(404, "not found")
            if source == "circulation":
                valid_move = destination != "circulation"
            else:
                valid_move = bool(source and destination == "circulation" and reason)
            if not valid_move:
                return _redirect_librarian("invalid", **redir_kw)
            transfer = store.transfer_inbox_event if inbox else store.transfer_staff_case
            moved = transfer(
                identifier, expected_department=source, target_department=destination,
                expected_version=expected_version,
                actor=principal.username, reason=reason, is_admin=principal.is_admin,
                **({"batch_seqs": batch_seqs} if inbox else {}),
            )
        return _redirect_librarian("transferred" if moved else "not-found", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/transfer")
    async def transfer_case(request: Request, case_id: int) -> Response:
        return await _transfer(request, case_id, inbox=False)

    @router.post("/dashboard/librarian/inbox/{event_seq}/transfer")
    async def transfer_inbox(request: Request, event_seq: int) -> Response:
        return await _transfer(request, event_seq, inbox=True)

    @router.post("/dashboard/librarian/cases/{case_id}/close")
    async def close_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if form.get("confirm") != "yes":
            return _redirect_librarian("invalid", **redir_kw)
        resolution_note = form.get("resolution_note", "").strip()
        if not _valid_resolution_note(resolution_note):
            return _redirect_librarian("invalid", **redir_kw)

        target = store.get_staff_case_target(case_id)
        if target is None or target.get("status") not in ("open", "replied") or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)
        closed = store.apply_to_history(
            epoch, store.close_staff_case, case_id,
            resolution_note=resolution_note,
            closed_by=principal.username,
            expected_department=None if principal.is_admin else (principal.department or ""),
        )
        if closed is None or closed.status != "closed":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.manual_closed",
            f"馆员手动结案工单 #{case_id}",
            flow_stage="馆员面板 → 手动结案",
            case_id=case_id,
            detail={"operator": principal.username, "has_note": bool(resolution_note)},
            store=store,
        )
        return _redirect_librarian("closed", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/ignore")
    async def ignore_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        reason = form.get("reason", "").strip()
        if not _valid_resolution_note(reason):
            return _redirect_librarian("invalid", **redir_kw)

        try:
            ignored = store.apply_to_history(
                epoch, store.ignore_staff_case, case_id,
                reason=reason,
                ignored_by=principal.username,
                ignore_version=form.get("ignore_version", "") if form.get("confirm") == "yes" else None,
                expected_department=None if principal.is_admin else (principal.department or ""),
            )
        except IgnoreConfirmationRequired:
            return _redirect_librarian("invalid", **redir_kw)
        except StaleIgnoreConfirmation:
            return _redirect_librarian("ignore-stale", **redir_kw)
        if ignored is None or ignored.status != "ignored":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.ignored",
            f"馆员忽略工单 #{case_id}",
            flow_stage="馆员面板 → 忽略无需回复",
            case_id=case_id,
            detail={
                "operator": principal.username,
                "case_kind": ignored.case_kind,
                "has_reason": bool(reason),
            },
            store=store,
        )
        return _redirect_librarian("ignored", **redir_kw)

    @router.post("/dashboard/librarian/cases/{case_id}/restore")
    async def restore_case_from_dashboard(request: Request, case_id: int) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if case_id < 1 or case_id > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)

        target = store.get_staff_case_target(case_id)
        if target is None or target.get("status") != "ignored" or (not principal.is_admin and not store.can_access_case(case_id, principal.department or "")):
            return _redirect_librarian("not-found", **redir_kw)
        try:
            restored = store.apply_to_history(
                epoch, store.restore_ignored_staff_case, case_id,
                ignore_version=form.get("ignore_version"),
                expected_department=None if principal.is_admin else (principal.department or ""),
            )
        except (IgnoreConfirmationRequired, StaleIgnoreConfirmation):
            return _redirect_librarian("restore-stale", **redir_kw)
        if restored is None or restored.status != "open":
            return _redirect_librarian("not-found", **redir_kw)
        log_info(
            "case",
            "case.restored",
            f"馆员恢复已忽略工单 #{case_id}",
            flow_stage="馆员面板 → 恢复待办",
            case_id=case_id,
            detail={"operator": principal.username},
            store=store,
        )
        return _redirect_librarian("restored", **redir_kw)

    def _reschedule_detached_batch(pipeline: Any, result: dict[str, Any]) -> None:
        batch_id = result.get("batch_id")
        if batch_id is None:
            return
        status = result["status"]
        if status == "open":
            pipeline.notify_scheduler()
        elif status == "processing" or (status == "flushed" and not pipeline.store.merge_enabled):
            # Emptying the active batch can unblock a queued batch for this reader.
            pipeline._cancel_batch_task(batch_id)
            pipeline._defer_immediate_batches(epoch=pipeline.store.maintenance_epoch, first_id=batch_id)

    @router.post("/dashboard/librarian/inbox/{event_seq}/ignore")
    async def ignore_inbox_from_dashboard(request: Request, event_seq: int) -> Response:
        return await _change_inbox_ignore(request, event_seq, ignored=True)

    @router.post("/dashboard/librarian/inbox/{event_seq}/restore")
    async def restore_inbox_from_dashboard(request: Request, event_seq: int) -> Response:
        return await _change_inbox_ignore(request, event_seq, ignored=False)

    async def _change_inbox_ignore(request: Request, event_seq: int, *, ignored: bool) -> Response:
        epoch = _request_history_epoch(request)
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)
        if not principal.is_admin and not store.can_access_inbox_event(event_seq, principal.department or "", write=True):
            return _plain_error(404, "not found")

        department = None if principal.is_admin else (principal.department or "")
        confirmed = form.get("confirm") == "yes"
        session = "session_version" in form
        try:
            if session:
                if not form["session_version"] or "batch_seqs" in form or "history_single" in form:
                    return _redirect_librarian("invalid", **redir_kw)
                result = store.apply_to_history(
                    epoch, store.set_inbox_session_ignored, event_seq,
                    session_version=form["session_version"], ignored=ignored, ignored_by=principal.username,
                    confirmed=confirmed, expected_department=department,
                )
            else:
                version = form.get("ignore_version")
                if ignored:
                    version = (version or "") if confirmed else None
                result = store.apply_to_history(
                    epoch, store.ignore_inbox_event if ignored else store.restore_ignored_inbox_event, event_seq,
                    require_unlinked=form.get("history_single") == "yes", batch_seqs=_inbox_batch_seqs(form),
                    ignore_version=version, expected_department=department,
                    **({"ignored_by": principal.username} if ignored else {}),
                )
        except IgnoreConfirmationRequired:
            return _redirect_librarian("invalid" if ignored else "restore-stale", **redir_kw)
        except StaleIgnoreConfirmation:
            return _redirect_librarian("ignore-stale" if ignored else "restore-stale", **redir_kw)
        if result is None:
            return _redirect_librarian("not-found", **redir_kw)
        if ignored:
            for batch in result["batches"] if session else (result,):
                _reschedule_detached_batch(request.app.state.support_pipeline, batch)
        action = "ignored" if ignored else "restored"
        label = "忽略" if ignored else "撤销忽略"
        case_key = action + "_case_id"
        log_info(
            "case", f"inbox.{action}", f"馆员{label}读者{'会话' if session else '私信'} #{event_seq}",
            flow_stage=f"馆员面板 → {label}私信", seq=event_seq, case_id=result.get(case_key),
            detail={"operator": principal.username, case_key: result.get(case_key),
                    "already_ignored": bool(result.get("already_ignored")), "session": session},
            store=store,
        )
        return _redirect_librarian(f"inbox-{action}", **redir_kw)

    @router.post("/dashboard/librarian/inbox/{event_seq}/to-feedback")
    async def convert_inbox_to_feedback(request: Request, event_seq: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        epoch = pipeline.staff_reply_epoch() if store is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER:
            return _redirect_librarian("invalid", **redir_kw)

        send_receipt = form.get("send_receipt", "").strip().lower() == "yes"
        if send_receipt and not principal.has_permission(PERM_REPLY_READER):
            return _plain_error(403, "reply permission required")
        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)

        target = store.get_inbox_event_target(event_seq)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        reader = (target["account_id"], target["reader_id"])
        reply_context = (
            pipeline.staff_reply_context(*reader, expected_epoch=epoch) if send_receipt
            else pipeline.reader_reply_locks.acquire(*reader)
        )
        async with reply_context as admitted_epoch:
            if send_receipt and admitted_epoch is None:
                return _redirect_librarian("not-found", **redir_kw)
            receipt_text = ""
            if send_receipt:
                tpl_cat = _active_template_catalog(request, store)
                receipt_text = (
                    (tpl_cat.get_reply("feedback") if tpl_cat is not None else "")
                    or store.get_builtin_template_overrides().get("feedback")
                    or FEEDBACK_RECEIVED_REPLY
                )
            converted = await asyncio.to_thread(
                store.convert_inbound_event_to_feedback,
                event_seq,
                batch_seqs=_inbox_batch_seqs(form),
                operator_username=principal.username,
                receipt_text=receipt_text or None,
                expected_maintenance_epoch=admitted_epoch if send_receipt else epoch,
            )
            if converted is None:
                return _redirect_librarian("not-found", **redir_kw)
            _reschedule_detached_batch(pipeline, converted)
            if not send_receipt:
                return _redirect_librarian(
                    "inbox-already-feedback" if converted.get("already_existed") else "inbox-to-feedback",
                    **redir_kw,
                )
            receipt_reply_id = converted.get("receipt_reply_id")
            receipt_status = converted.get("receipt_status")
            if receipt_reply_id is None:
                return _redirect_librarian("inbox-already-feedback", **redir_kw)
            if receipt_status == "sent":
                return _redirect_librarian(
                    "inbox-already-feedback" if converted.get("already_existed") else "inbox-to-feedback-sent",
                    **redir_kw,
                )
            if receipt_status in {"unknown", "sending"}:
                return _redirect_librarian("send-unknown", **redir_kw)
            if receipt_status == "failed":
                return _redirect_librarian("inbox-feedback-receipt-failed", **redir_kw)
            delivery = await pipeline.deliver_pending_feedback_receipt(
                int(receipt_reply_id), expected_maintenance_epoch=admitted_epoch,
            )
            if not delivery.get("ok"):
                return _redirect_librarian(
                    "send-unknown" if delivery.get("status") == "unknown"
                    else "inbox-feedback-receipt-failed",
                    **redir_kw,
                )
        return _redirect_librarian("inbox-to-feedback-sent", **redir_kw)

    @router.post("/dashboard/librarian/inbox/{event_seq}/to-staff")
    async def escalate_inbox_to_staff(request: Request, event_seq: int) -> Response:
        pipeline = getattr(request.app.state, "support_pipeline", None)
        epoch = pipeline.staff_reply_epoch() if pipeline is not None else None
        principal, error = await _auth(
            request,
            required_permission=PERM_CLOSE_CASE,
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        redir_kw = _librarian_redirect_kwargs(form, request.query_params)
        batch_seqs = _inbox_batch_seqs(form)
        if event_seq < 1 or event_seq > _MAX_SQLITE_INTEGER or batch_seqs == ():
            return _redirect_librarian("invalid", **redir_kw)

        if epoch is None:
            return _redirect_librarian("not-found", **redir_kw)
        target = store.get_inbox_event_target(event_seq, batch_seqs=batch_seqs)
        if target is None:
            return _redirect_librarian("not-found", **redir_kw)
        async with pipeline.staff_reply_context(target["account_id"], target["reader_id"], epoch) as admitted:
            if admitted is None:
                return _redirect_librarian("not-found", **redir_kw)
            if not principal.is_admin and not store.can_access_inbox_event(event_seq, principal.department or "", write=True):
                return _plain_error(404, "not found")
            escalated = await asyncio.to_thread(
                store.escalate_inbound_event_to_staff_case,
                event_seq,
                operator_username=principal.username,
                expected_department=None if principal.is_admin else (principal.department or ""),
                batch_seqs=batch_seqs,
            )
        if escalated is None:
            return _redirect_librarian("not-found", **redir_kw)
        return _redirect_librarian(
            "inbox-already-staff" if escalated.get("already_existed") else "inbox-to-staff",
            **redir_kw,
        )

    @router.get("/dashboard/admin")
    async def admin_dashboard(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        store = _store_from_request(request)
        if pipeline is None or store is None:
            return _plain_error(503, "dashboard data unavailable")
        return _response(
            await asyncio.to_thread(
                _admin_dashboard,
                pipeline,
                store,
                principal=principal,
                result=request.query_params.get("result", ""),
                query_params=request.query_params,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin"),
                site_branding=_site_branding_from_request(request, store),
                learned_targets=_learned_target_options(request, store),
            ),
            headers=_ADMIN_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/history/backup")
    async def admin_history_backup(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await _read_form(request, max_bytes=4096)
        include_media = bool(
            form and form.get("include_media", "").strip().lower() in {"1", "true", "on", "yes"}
        )
        include_assets = bool(
            form and form.get("include_assets", "").strip().lower() in {"1", "true", "on", "yes"}
        )
        asset_dirs: dict[str, Path | None] | None = None
        asset_stats: dict[str, int] = {}
        if include_assets:
            corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(
                request, store
            )
            templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
            prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
            eval_dir = _eval_dir_from_request(request, store)
            workspace = getattr(request.app.state, "eval_workspace", None)
            asset_dirs = {
                "static_corpus": corpus_dir,
                "corpus": dynamic_corpus_dir,
                "static_presets": corpus_dir,
                "presets": dynamic_presets_dir,
                "templates": templates_dir,
                "filters": filters_dir,
                "prompts": prompts_dir,
                "policies": policies_dir,
                "eval": eval_dir,
                "static_eval": workspace.static_cases_path if isinstance(workspace, EvalWorkspace) else None,
                "runtime_root": resolve_runtime_root(
                    dynamic_corpus_dir=dynamic_corpus_dir,
                    dynamic_presets_dir=dynamic_presets_dir,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                    eval_dir=eval_dir,
                    db_path=store.db_path,
                ),
            }
        relay_store = getattr(request.app.state, "relay_store", None)
        now_epoch = store.now()
        try:
            async with preset_publish_lock, templates_lock, filters_lock, prompts_lock, policies_lock:
                zip_bytes, counts, includes_relay, media_count, media_omitted_count = await asyncio.to_thread(
                    dashboard_backup.build_history_backup_zip,
                    store,
                    relay_store=relay_store,
                    operator=principal.username,
                    now_epoch=now_epoch,
                    include_media=include_media,
                    include_assets=include_assets,
                    asset_dirs=asset_dirs,
                    asset_stats=asset_stats,
                )
        except dashboard_backup.InvalidBackupAsset as exc:
            return _plain_error(409, f"无法恢复「{exc.relative_path}」。请检查文件内容和标识冲突，修正后再备份。")
        except ValueError as exc:
            if str(exc) == "unsafe_backup_asset":
                return _plain_error(409, "资产中有隐藏文件、符号链接或不支持的文件名。请先整理资产或离线完整备份。")
            if str(exc) != "backup_too_large":
                raise
            return _plain_error(413, "数据超过在线恢复上限，请另行完整备份后再清空历史。")
        total_rows = sum(counts.values())
        asset_count = int(asset_stats.get("asset_file_count", 0))
        stamp = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y%m%d-%H%M%S")
        filename = f"wechat-support-backup-{stamp}.zip"
        extra_parts: list[str] = []
        if media_count > 0:
            extra_parts.append(f"图片 {media_count} 张")
        if media_omitted_count > 0:
            extra_parts.append(f"略过图片 {media_omitted_count} 张")
        if asset_count > 0:
            extra_parts.append(f"资产 {asset_count} 个")
        extra_summary = f"，{'，'.join(extra_parts)}" if extra_parts else ""
        log_info(
            "dashboard",
            "history.backed_up",
            f"管理员一键备份历史数据（业务表 {total_rows} 行{extra_summary}，ZIP {len(zip_bytes)} 字节）",
            flow_stage="服务总览 → 一键备份数据",
            detail={
                "history_total_rows": total_rows,
                "table_counts": counts,
                "includes_relay_log": includes_relay,
                "includes_media": bool(include_media and media_count > 0),
                "media_file_count": media_count,
                "media_truncated": media_omitted_count > 0,
                "media_omitted_count": media_omitted_count,
                "includes_assets": asset_stats.get("includes_assets", False),
                "asset_file_count": asset_count,
                "asset_omitted_count": 0,
                "zip_bytes": len(zip_bytes),
                "operator": principal.username,
            },
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Backup-Rows": str(total_rows),
            "X-Backup-Media-Truncated": str(media_omitted_count),
            "X-Backup-Assets": str(asset_count),
        }
        return Response(content=zip_bytes, media_type="application/zip", headers=headers)

    @router.post("/dashboard/admin/history/restore")
    async def admin_history_restore(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, uploads, status = await _read_multipart_uploads(
            request, max_bytes=dashboard_backup.MAX_BACKUP_UPLOAD_BYTES
        )
        if status == 413:
            return _redirect_admin("history-restore-too-large")
        if status != 200:
            return _plain_error(400, "invalid multipart form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if fields.get("confirm", "").strip() != "yes" or not uploads or not uploads[0][1]:
            return _redirect_admin("history-restore-invalid")

        filename, payload = uploads[0]
        include_config = fields.get("include_config", "").strip().lower() in {"1", "true", "on", "yes"}
        restore_assets = fields.get("restore_assets", "").strip().lower() in {"1", "true", "on", "yes"}
        pipeline = getattr(request.app.state, "support_pipeline", None)
        relay_store = getattr(request.app.state, "relay_store", None)
        try:
            extracted_assets: dict[str, bytes] = {}
            empty_categories: set[str] = set()
            with tempfile.TemporaryDirectory(prefix="wechat-support-restore-") as tmpdir:
                tmp_root = Path(tmpdir)
                sqlite_path, relay_bytes, media_files = await asyncio.to_thread(
                    dashboard_backup.extract_backup_upload,
                    filename,
                    payload,
                    tmp_root,
                    extracted_assets=extracted_assets if restore_assets else None,
                    empty_categories=empty_categories,
                )
                validated_assets: tuple[dict[str, dict[str, str]], str | None] | None = None
                reload_config = getattr(pipeline, "_reload_restored_configuration", None)
                media_store = store.media_store
                media_stats: dict[str, int] = {}
                target_dirs: dict[str, Path | None] = {}
                if restore_assets and (extracted_assets or empty_categories):
                    _, corpus_dir, presets_dir, _, _, _ = _rag_paths_from_request(request, store)
                    templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
                    prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
                    target_dirs = {
                        "corpus": corpus_dir,
                        "presets": presets_dir,
                        "templates": templates_dir,
                        "filters": filters_dir,
                        "prompts": prompts_dir,
                        "policies": policies_dir,
                        "eval": _eval_dir_from_request(request, store),
                    }

                def _reload_responder_cats(
                    responder_obj: Any, cats: set[str], *, ignore_errors: bool = False
                ) -> None:
                    if responder_obj is None:
                        return
                    reload_map = (
                        ("presets", "reload_presets"),
                        ("templates", "reload_templates"),
                        ("filters", "reload_filter_rules"),
                        ("prompts", "reload_prompts"),
                        ("policies", "reload_policies"),
                    )
                    for cat, method_name in reload_map:
                        if cat in cats and hasattr(responder_obj, method_name):
                            try:
                                getattr(responder_obj, method_name)()
                            except Exception:
                                if not ignore_errors:
                                    raise

                def _restore_history() -> tuple[dict[str, int], int, int]:
                    eval_dir = target_dirs.get("eval")
                    eval_guard = eval_case_bank_lock(eval_dir) if eval_dir is not None else nullcontext()
                    corpus_dir = target_dirs.get("corpus")
                    corpus_guard = _lock_corpus_writes(corpus_dir) if corpus_dir is not None else nullcontext()
                    with dashboard_backup.relay_history_guard(relay_store), eval_guard, corpus_guard:
                        prev_sqlite_path = tmp_root / "pre-restore.sqlite"
                        sqlite_budget = dashboard_backup.MAX_BACKUP_SQLITE_BYTES
                        store.export_sqlite_backup(prev_sqlite_path, max_bytes=sqlite_budget)
                        if prev_sqlite_path.stat().st_size > sqlite_budget:
                            raise ValueError("backup_too_large")

                        restore_log = relay_bytes is not None and callable(getattr(relay_store, "restore_bytes", None))
                        restore_epoch = store.maintenance_epoch + 1
                        stage_restore = getattr(relay_store, "stage_history_restore", None)
                        publish_restore = getattr(relay_store, "publish_history_restore", None)
                        mark_rollback = getattr(relay_store, "mark_history_restore_rollback", None)
                        resolve_restore = getattr(relay_store, "restore_history_restore", None)
                        finish_restore = getattr(relay_store, "finish_history_restore", None)
                        restore_journal = all(callable(method) for method in (
                            stage_restore, mark_rollback, resolve_restore, finish_restore,
                        ))
                        if restore_log and (not restore_journal or not callable(publish_restore)):
                            raise RuntimeError("relay_history_restore_not_recoverable")

                        asset_stage = None
                        asset_write_started = assets_committed = assets_undone = False
                        rebuild_request_recorded = False
                        if validated_assets is not None:
                            by_category, seed_state_text = validated_assets
                            asset_stage, seed_targets = stage_asset_restore(
                                store.db_path, restore_epoch, by_category, seed_state_text, target_dirs,
                                max_bytes=dashboard_backup._MAX_BACKUP_ASSETS_TOTAL_BYTES,
                                max_files=dashboard_backup._MAX_BACKUP_ASSET_FILES,
                            )
                        try:
                            if restore_journal:
                                stage_restore(
                                    restore_epoch, relay_bytes if restore_log else None,
                                    max_bytes=dashboard_backup.MAX_BACKUP_RELAY_BYTES,
                                )
                            try:
                                restored = store.restore_from_sqlite(
                                    sqlite_path, include_config=include_config, media_files=media_files,
                                    sync_media=True, media_stats=media_stats, defer_media_cleanup=True,
                                )
                                if include_config and callable(reload_config):
                                    reload_config()
                                restored_log = int(publish_restore(restore_epoch) or 0) if restore_log else 0
                                assets_restored = 0
                                if asset_stage is not None:
                                    responder = _responder_from_request(request)
                                    asset_write_started = True
                                    assets_restored, restored_cats, has_tier2 = _write_validated_backup_assets(
                                        by_category, seed_targets, target_dirs=target_dirs,
                                        runtime_root=store.db_path.parent,
                                    )
                                    assets_restored += int(seed_state_text is not None)
                                    _reload_responder_cats(responder, restored_cats)
                                    if has_tier2:
                                        request_corpus_index_rebuild(store.db_path, restore_epoch)
                                        rebuild_request_recorded = True
                                if restore_journal:
                                    finish_restore(restore_epoch)
                                store.cleanup_restored_media(retry_staged=False)
                                assets_committed = True
                            except Exception:
                                committed_epoch = store.maintenance_epoch
                                if committed_epoch < restore_epoch:
                                    acknowledge_corpus_index_rebuild(store.db_path, restore_epoch)
                                    if restore_journal:
                                        resolve_restore(committed_epoch)
                                    raise
                                if asset_write_started:
                                    asset_stage = mark_asset_restore_rollback(asset_stage)
                                try:
                                    if asset_write_started:
                                        _restore_backup_asset_targets(asset_stage, target_dirs)
                                        _reload_responder_cats(responder, set(by_category), ignore_errors=True)
                                    assets_undone = True
                                finally:
                                    try:
                                        rollback_epoch = restore_epoch + (committed_epoch >= restore_epoch)
                                        if restore_journal:
                                            mark_rollback(restore_epoch, rollback_epoch)
                                    finally:
                                        try:
                                            store.restore_from_sqlite(
                                                prev_sqlite_path,
                                                include_config=include_config,
                                                preserve_pending_work=True,
                                                defer_media_cleanup=True,
                                            )
                                            store.cleanup_restored_media(retry_staged=True)
                                            if asset_write_started and "corpus" in by_category:
                                                rebuild_request_recorded = False
                                                request_corpus_index_rebuild(store.db_path, rollback_epoch)
                                                rebuild_request_recorded = True
                                        finally:
                                            if restore_journal:
                                                resolve_restore(store.maintenance_epoch)
                                            if include_config and callable(reload_config):
                                                reload_config()
                                if rebuild_request_recorded:
                                    _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(
                                        reason=f"history_restore_rollback:{principal.username}"
                                    )
                                raise
                        finally:
                            if asset_stage is not None and (
                                assets_committed or store.maintenance_epoch < restore_epoch
                                or (assets_undone and store.maintenance_epoch > restore_epoch)
                            ) and (
                                not asset_write_started or "corpus" not in by_category or rebuild_request_recorded
                            ):
                                finish_asset_restore(asset_stage)
                    # The request may be cancelled even when this worker commits successfully.
                    if rebuild_request_recorded:
                        _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(
                            reason=f"history_restore:{principal.username}"
                        )
                    return restored, restored_log, assets_restored

                run_maintenance = getattr(pipeline, "_run_history_maintenance", asyncio.to_thread)
                if target_dirs:
                    async with preset_publish_lock, templates_lock, filters_lock, prompts_lock, policies_lock:
                        validated_assets = await asyncio.to_thread(
                            dashboard_backup.validate_backup_assets, extracted_assets,
                            target_dirs=target_dirs, empty_categories=empty_categories,
                        )
                        restored_counts, relay_restored, assets_restored = await run_maintenance(_restore_history)
                else:
                    restored_counts, relay_restored, assets_restored = await run_maintenance(_restore_history)
                media_restored = int(media_stats.get("media_restored", 0))
                media_expired = int(media_stats.get("media_expired", 0))
                media_pending = int(media_stats.get("media_pending", 0))
            total_restored = sum(int(v) for v in restored_counts.values())
            restore_result = "history-restore-media-pending" if media_pending else "history-restored"
            media_summary = f"，本地图片已发布 {media_restored} 张" if media_restored > 0 else ""
            pending_summary = f"，另有 {media_pending} 张仍在暂存待重试" if media_pending else ""
            assets_summary = f"，Markdown 资产 {assets_restored} 个" if assets_restored > 0 else ""
            (log_warning if media_pending else log_info)(
                "dashboard",
                "history.restore_media_pending" if media_pending else "history.restored",
                f"管理员导入备份恢复历史数据（数据库 {total_restored} 行，中继日志 {relay_restored} 条{media_summary}{pending_summary}{assets_summary}）",
                flow_stage="服务总览 → 导入备份恢复",
                detail={
                    "restored_total": total_restored,
                    "restored_tables": restored_counts,
                    "relay_restored": relay_restored,
                    "media_restored": media_restored,
                    "media_expired": media_expired,
                    "media_pending": media_pending,
                    "assets_restored": assets_restored,
                    "restore_assets": restore_assets,
                    "include_config": include_config,
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_admin(
                restore_result,
                restored=total_restored,
                relay=relay_restored,
                media=media_restored,
                media_pending=media_pending,
                assets=assets_restored,
            )
        except ValueError as exc:
            reason = str(exc)
            log_warning(
                "dashboard",
                "history.restore_rejected",
                f"管理员导入备份校验未通过：{reason}",
                flow_stage="服务总览 → 导入备份拒绝",
                detail={"reason": reason, "operator": principal.username},
                store=store,
            )
            if reason == "backup_too_large":
                return _redirect_admin("history-restore-too-large")
            return _redirect_admin("history-restore-corrupt")
        except Exception:
            log_warning(
                "dashboard",
                "history.restore_failed",
                "管理员导入备份恢复失败",
                flow_stage="服务总览 → 导入备份失败",
                detail={"operator": principal.username},
                store=store,
            )
            return _redirect_admin("history-restore-failed")

    @router.post("/dashboard/admin/history/clear")
    async def admin_history_clear(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        pipeline = getattr(request.app.state, "support_pipeline", None)
        relay_store = getattr(request.app.state, "relay_store", None)
        cleanup_epoch_raw = form.get("cleanup_epoch", "").strip()
        run_maintenance = getattr(pipeline, "_run_history_maintenance", asyncio.to_thread)
        if cleanup_epoch_raw:
            try:
                if not cleanup_epoch_raw.isdecimal() or int(cleanup_epoch_raw) < 1:
                    raise ValueError
                cleanup_epoch = int(cleanup_epoch_raw)
            except ValueError:
                return _redirect_admin("history-clear-stale")
            # Cleanup owns only isolated files. Do not cancel current reader tasks.
            outcome = await asyncio.to_thread(store.retry_history_clear_cleanup, cleanup_epoch, relay_store)
            if outcome is None:
                return _redirect_admin("history-clear-stale")
            return _redirect_admin(
                "history-clear-cleanup-done" if outcome else "history-clear-cleanup-pending"
            )

        confirm = form.get("confirm", "").strip()
        confirm_phrase = form.get("confirm_phrase", "").strip()
        if confirm != "yes" or confirm_phrase != CLEAR_HISTORY_CONFIRM_PHRASE:
            return _redirect_admin("history-clear-invalid")
        try:
            pending_epoch = store.history_clear_cleanup_epoch()
            if pending_epoch is not None:
                return _redirect_admin("history-clear-cleanup-pending")

            run_clear = getattr(store, "clear_operational_history_with_relay", None)
            if relay_store is not None and not callable(run_clear):
                raise RuntimeError("relay_history_clear_not_recoverable")
            operation = (
                lambda: run_clear(relay_store)
                if callable(run_clear)
                else (store.clear_operational_history(), 0, None)
            )
            deleted_counts, relay_cleared, pending_epoch = await run_maintenance(operation)
            total_deleted = sum(int(v) for v in deleted_counts.values())
            log_info(
                "dashboard",
                "history.cleared",
                f"管理员清空全部历史记录（数据库 {total_deleted} 行，中继日志 {relay_cleared} 条）",
                flow_stage="服务总览 → 清空历史记录",
                detail={
                    "deleted_total": total_deleted,
                    "deleted_tables": deleted_counts,
                    "relay_cleared": relay_cleared,
                    "operator": principal.username,
                },
                store=store,
            )
            if pending_epoch is not None:
                log_warning(
                    "dashboard", "history.clear_cleanup_pending",
                    "业务历史已清空；部分旧文件仍隔离等待安全重试",
                    flow_stage="服务总览 → 清空历史清理重试",
                    detail={"epoch": pending_epoch, "operator": principal.username},
                    store=store,
                )
                return _redirect_admin("history-clear-cleanup-pending", deleted=total_deleted)
            return _redirect_admin("history-cleared", deleted=total_deleted, relay=relay_cleared)
        except HistoryClearCleanupPending:
            return _redirect_admin("history-clear-cleanup-pending")
        except Exception:
            log_warning(
                "dashboard",
                "history.clear_failed",
                "管理员清空历史记录失败",
                flow_stage="服务总览 → 清空历史失败",
                detail={"operator": principal.username},
                store=store,
            )
            return _redirect_admin("history-clear-failed")

    @router.get("/dashboard/feedback/export")
    async def export_feedback_document(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        fmt = (request.query_params.get("format") or "md").strip().lower() or "md"
        if fmt not in VALID_FEEDBACK_EXPORT_FORMATS:
            return _plain_error(400, "invalid export format")
        now_epoch = store.now()

        def _fetch_and_format() -> tuple[bytes, str, int, bool]:
            items, truncated = store.export_feedbacks(
                limit=DEFAULT_FEEDBACK_EXPORT_LIMIT,
                include_notes=principal.is_admin or principal.department == "circulation",
            )
            body, media = _format_feedback_export(
                items,
                fmt=fmt,
                now_epoch=now_epoch,
                operator=principal.username,
                truncated=truncated,
            )
            return body, media, len(items), truncated

        body_bytes, media_type, exported_count, truncated = await asyncio.to_thread(_fetch_and_format)
        stamp = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y%m%d-%H%M%S")
        ext = "csv" if fmt == "csv" else "md"
        filename = f"library-feedback-{stamp}.{ext}"
        disposition = f'attachment; filename="{filename}"'
        if ext == "csv" and truncated:
            fallback = f"library-feedback-{stamp}-truncated-latest-{exported_count}.csv"
            marked = quote(f"已截断-仅最新{exported_count}条-{filename}", safe="")
            disposition = f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{marked}'
        log_info(
            "dashboard",
            "feedback.exported",
            f"导出读者意见反馈文档：{exported_count} 条（{ext.upper()}）",
            flow_stage="意见反馈 → 导出文档",
            detail={
                "format": ext,
                "count": exported_count,
                "truncated": truncated,
                "operator": principal.username,
            },
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": disposition,
            "X-Export-Count": str(exported_count),
            "X-Export-Truncated": "true" if truncated else "false",
        }
        return Response(content=body_bytes, media_type=media_type, headers=headers)

    @router.get(FLOW_PAGE_PATH)
    async def dashboard_flow_page(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        raw_flow = await asyncio.to_thread(
            store.list_flow_events,
            limit=24,
            include_content=True,
            department=None if principal.is_admin else (principal.department or ""),
        )
        flow_payload = build_flow_feed_payload(raw_flow)
        snapshot = str(flow_payload.get("snapshot_at_utc8") or "")
        main = (
            _compact_page_head(
                title="实时消息分流航图",
                snapshot=snapshot,
            )
            + '<div class="flow-page">'
            + render_flow_radar_panel(flow_payload)
            + "</div>"
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="flow",
                main=main,
                footer="分流航图",
                script=FLOW_SCRIPT,
                extra_css=FLOW_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default=FLOW_PAGE_PATH),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_FLOW_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.get(FLOW_FEED_PATH)
    async def dashboard_flow_feed(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        params = request.query_params
        after_seq = _parse_optional_log_int(params.get("after_seq"), allow_zero=True)
        after_run_id = _parse_optional_log_int(params.get("after_run_id"), allow_zero=True)
        raw_limit = _parse_optional_log_int(params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else 24, 40))
        raw_flow = await asyncio.to_thread(
            store.list_flow_events,
            after_seq=after_seq,
            after_run_id=after_run_id,
            through_seq=_parse_optional_log_int(params.get("through_seq"), allow_zero=True),
            through_run_id=_parse_optional_log_int(params.get("through_run_id"), allow_zero=True),
            page_after_seq=_parse_optional_log_int(params.get("page_after_seq")) or 0,
            limit=limit,
            include_content=True,
            include_counts=after_seq is None and after_run_id is None and params.get("include_counts") != "0",
            department=None if principal.is_admin else (principal.department or ""),
        )
        return JSONResponse(
            build_flow_feed_payload(raw_flow),
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag")
    async def admin_rag_docs_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, _, staged_dir = (
            _rag_paths_from_request(request, store)
        )
        templates_dir, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        manager = _rag_promotion_manager_from_request(request, store)
        inventory = await asyncio.to_thread(
            load_rag_document_inventory,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            index_dir=active_index_dir,
            staged_dir=staged_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
            seed_assets_dir=seed_assets_dir,
        )
        tab = request.query_params.get("tab", "all").strip().lower()
        if tab not in VALID_RAG_TABS:
            tab = "all"
        query = request.query_params.get("q", "").strip()[:120]
        notice, notice_kind = _rag_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="RAG 文档与知识卡片",
            )
            + render_admin_rag_page(
                inventory,
                active_tab=tab,
                query=query,
                notice=notice,
                notice_kind=notice_kind,
                rebuild_status=manager.get_rebuild_status(),
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="RAG 文档库",
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/upload")
    async def admin_rag_upload_markdown(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        fields, uploads, status = await _read_multipart_uploads(request)
        if status == 413:
            return _redirect_rag("upload-too-large", tab="staged")
        if status != 200:
            return _plain_error(400, "invalid multipart form")

        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, staged_dir = _rag_paths_from_request(
            request, store
        )
        templates_dir, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        live_policy_catalog = _active_policy_catalog(request, store)
        clean_obsidian = fields.get("clean_obsidian", "").lower() in {"1", "true", "on", "yes"}
        raw_layer = (fields.get("target_layer") or "staged").strip().lower() or "staged"
        target_layer = raw_layer if raw_layer in VALID_UPLOAD_LAYERS else "staged"
        req_tab = (fields.get("tab") or "staged").strip().lower()
        safe_req_tab = req_tab if req_tab in VALID_RAG_TABS else "all"

        if target_layer == "staged":
            try:
                outcome = await asyncio.to_thread(
                    save_uploaded_markdown_files,
                    staged_dir,
                    uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab="staged")
            archive_full = bool(outcome.get("archive_full"))
            if not archive_full and outcome["saved"] <= 0:
                return _redirect_rag("upload-empty", tab="staged")
            return _redirect_rag(
                "upload-archive-full" if archive_full else "uploaded",
                tab="staged",
                saved=outcome["saved"],
                skipped=outcome["skipped"],
            )

        dest_tab = target_layer if target_layer in VALID_RAG_TABS else safe_req_tab
        entries, unpack_errors, unsafe_zip = await asyncio.to_thread(
            unpack_asset_upload_entries,
            uploads,
        )
        if unsafe_zip:
            return _redirect_rag("upload-unsafe-zip", tab=dest_tab)
        if not entries:
            return _redirect_rag("upload-empty", tab=dest_tab)

        skipped_count = len(unpack_errors)
        prepared_uploads: list[tuple[str, str, Path | None]] = []
        prepared_corpus_uploads: list[tuple[str, str, str]] = []
        seen_paths: set[Path] = set()
        seen_preset_ids: set[str] = set()
        staged_fallback_uploads: list[tuple[str, bytes]] = []

        for hint_dir, leaf_name, raw_bytes in entries:
            if not raw_bytes or b"\x00" in raw_bytes:
                skipped_count += 1
                continue
            try:
                decoded = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                skipped_count += 1
                continue
            if not decoded.strip():
                skipped_count += 1
                continue

            eff_layer = (
                classify_markdown_asset_layer(hint_dir, leaf_name, decoded)
                if target_layer == "auto"
                else target_layer
            )
            target_path: Path | None = None
            if eff_layer in {"tier2", "background"}:
                prefix = "0." if eff_layer == "tier2" else "9."
                candidate_name = (
                    leaf_name
                    if leaf_name.startswith(prefix) and leaf_name.lower().endswith(".md")
                    else ""
                )
                val_c = await asyncio.to_thread(
                    validate_corpus_markdown,
                    decoded,
                    filename=candidate_name,
                    prefix=prefix,
                )
                if not val_c.ok:
                    skipped_count += 1
                    continue
                if candidate_name:
                    target_name = candidate_name
                else:
                    clean_title = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]+', " ", val_c.title).strip(" .")[:60]
                    target_name = f"{prefix} {clean_title or 'doc'}.md"
                root = dynamic_corpus_dir.resolve()
                candidate = root / target_name
                if candidate.parent == root:
                    target_path = candidate
                decoded = val_c.normalized_markdown
            elif eff_layer == "presets":
                if dynamic_presets_dir is None:
                    skipped_count += 1
                    continue
                val_p = await asyncio.to_thread(
                    validate_preset_markdown,
                    decoded,
                    expected_preset_id="",
                    policy_catalog=live_policy_catalog,
                )
                if not val_p.ok:
                    skipped_count += 1
                    continue
                # Preset writes retire older files with the same ID, even if the title changed.
                if val_p.preset_id in seen_preset_ids:
                    return _redirect_rag("upload-conflict", tab=dest_tab)
                seen_preset_ids.add(val_p.preset_id)
                prepared_uploads.append((eff_layer, decoded, None))
                continue
            elif eff_layer == "templates":
                val_t = await asyncio.to_thread(validate_template_markdown, decoded, allow_overwrite=True)
                if val_t.ok:
                    target_path = templates_dir.resolve() / f"{val_t.template_id}.md"
            elif eff_layer == "filters":
                val_f = await asyncio.to_thread(validate_filter_rule_markdown, decoded, allow_overwrite=True)
                if val_f.ok:
                    target_path = filters_dir.resolve() / f"{val_f.rule_id}.md"
            elif eff_layer == "prompts":
                val_pr = await asyncio.to_thread(validate_prompt_markdown, decoded, allow_overwrite=True)
                if val_pr.ok:
                    target_path = prompts_dir.resolve() / f"{val_pr.prompt_id}.md"
            elif eff_layer == "policies":
                val_po = await asyncio.to_thread(validate_policy_markdown, decoded, allow_overwrite=True)
                if val_po.ok:
                    target_path = policies_dir.resolve() / f"{val_po.policy_id}.md"
            else:
                staged_fallback_uploads.append((leaf_name, raw_bytes))
                continue

            if target_path is None:
                skipped_count += 1
                continue
            if target_path in seen_paths:
                return _redirect_rag("upload-conflict", tab=dest_tab)
            seen_paths.add(target_path)
            if eff_layer in {"tier2", "background"}:
                prepared_corpus_uploads.append((eff_layer, target_path.name, decoded))
            else:
                prepared_uploads.append((eff_layer, decoded, target_path))

        saved_count = 0
        touched_tier2 = False
        touched_presets = False
        touched_templates = False
        touched_filters = False
        touched_prompts = False
        touched_policies = False
        staged_res: dict[str, Any] | None = None
        if prepared_corpus_uploads:
            corpus_manager = _rag_promotion_manager_from_request(request, store)

            def save_staged_fallbacks() -> bool:
                nonlocal staged_res
                if not staged_fallback_uploads:
                    return True
                staged_res = save_uploaded_markdown_files(
                    staged_dir,
                    staged_fallback_uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                    reject_duplicate_targets=True,
                )
                return not bool(staged_res.get("conflict"))

            try:
                corpus_paths = await asyncio.to_thread(
                    corpus_manager.import_corpus_documents,
                    [(filename, content) for _, filename, content in prepared_corpus_uploads],
                    before_create=save_staged_fallbacks,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=dest_tab)
            except FileExistsError:
                return _redirect_rag("upload-conflict", tab=dest_tab)
            except OSError:
                skipped_count += len(prepared_corpus_uploads)
            else:
                if corpus_paths is None:
                    return _redirect_rag("upload-conflict", tab=dest_tab)
                saved_count += len(corpus_paths)
                touched_tier2 = any(layer == "tier2" for layer, _, _ in prepared_corpus_uploads)
            if staged_res is not None:
                saved_count += int(staged_res.get("saved", 0))
                skipped_count += int(staged_res.get("skipped", 0))

        if staged_fallback_uploads and not prepared_corpus_uploads:
            try:
                staged_res = await asyncio.to_thread(
                    save_uploaded_markdown_files,
                    staged_dir,
                    staged_fallback_uploads,
                    clean_obsidian=clean_obsidian,
                    policy_catalog=live_policy_catalog,
                    reject_duplicate_targets=True,
                )
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=dest_tab)
            if staged_res.get("conflict"):
                return _redirect_rag("upload-conflict", tab=dest_tab)
            saved_count += int(staged_res.get("saved", 0))
            skipped_count += int(staged_res.get("skipped", 0))

        for eff_layer, decoded, target_path in prepared_uploads:
            if eff_layer == "presets":
                assert dynamic_presets_dir is not None
                async with preset_publish_lock:
                    eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
                    try:
                        cur_catalog = await asyncio.to_thread(
                            PresetCatalog.from_corpus_dirs,
                            eff_sp,
                            eff_dp,
                        )
                    except Exception:
                        cur_catalog = PresetCatalog([])
                    val_p = await asyncio.to_thread(
                        validate_preset_for_create_or_import,
                        decoded,
                        catalog=cur_catalog,
                        allow_existing_id=True,
                        policy_catalog=live_policy_catalog,
                    )
                    if not val_p.ok:
                        skipped_count += 1
                        continue
                    snap = await asyncio.to_thread(
                        snapshot_dynamic_preset_files,
                        dynamic_presets_dir,
                        val_p.preset_id,
                    )
                    written_p: Path | None = None
                    try:
                        written_p = await asyncio.to_thread(
                            write_dynamic_preset,
                            dynamic_presets_dir,
                            preset_id=val_p.preset_id,
                            title=val_p.title,
                            aliases=val_p.aliases,
                            applicability=val_p.applicability,
                            body=val_p.body,
                        )
                        await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                    except (ValueError, OSError):
                        try:
                            await asyncio.to_thread(
                                restore_dynamic_preset_files,
                                dynamic_presets_dir,
                                val_p.preset_id,
                                snap,
                                written_p,
                            )
                        except OSError:
                            pass
                        skipped_count += 1
                        continue
                    saved_count += 1
                    touched_presets = True
            elif eff_layer == "templates":
                async with templates_lock:
                    ok_t, _, _ = await asyncio.to_thread(
                        save_template_markdown,
                        templates_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_t:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_templates = True
            elif eff_layer == "filters":
                async with filters_lock:
                    await asyncio.to_thread(
                        ensure_filters_dir_initialized,
                        filters_dir,
                        seed_assets_dir=seed_assets_dir,
                    )
                    ok_f, _, _ = await asyncio.to_thread(
                        save_filter_rule_markdown,
                        filters_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_f:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_filters = True
            elif eff_layer == "prompts":
                async with prompts_lock:
                    ok_pr, _, _ = await asyncio.to_thread(
                        save_prompt_markdown,
                        prompts_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_pr:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_prompts = True
            elif eff_layer == "policies":
                async with policies_lock:
                    ok_po, _, _ = await asyncio.to_thread(
                        save_policy_markdown,
                        policies_dir,
                        decoded,
                        allow_overwrite=True,
                    )
                if not ok_po:
                    skipped_count += 1
                    continue
                saved_count += 1
                touched_policies = True

        responder = _responder_from_request(request)
        if responder is not None:
            if touched_presets and hasattr(responder, "reload_presets"):
                await asyncio.to_thread(responder.reload_presets)
            if touched_templates and hasattr(responder, "reload_templates"):
                await asyncio.to_thread(responder.reload_templates)
            if touched_filters and hasattr(responder, "reload_filter_rules"):
                await asyncio.to_thread(responder.reload_filter_rules)
            if touched_prompts and hasattr(responder, "reload_prompts"):
                await asyncio.to_thread(responder.reload_prompts)
            if touched_policies and hasattr(responder, "reload_policies"):
                await asyncio.to_thread(responder.reload_policies)
        if touched_tier2:
            _rag_promotion_manager_from_request(request, store).trigger_index_rebuild(reason=f"import:{principal.username}")

        archive_full = bool(staged_res and staged_res.get("archive_full"))
        if saved_count <= 0:
            return _redirect_rag("upload-archive-full" if archive_full else "upload-empty", tab=dest_tab)

        log_info(
            "rag",
            "assets.imported",
            f"管理员批量导入 {saved_count} 个 Markdown 资产（target_layer={target_layer}，跳过 {skipped_count}）",
            flow_stage="知识与规则 → 批量导入资产",
            detail={
                "operator": principal.username,
                "target_layer": target_layer,
                "saved": saved_count,
                "skipped": skipped_count,
                "touched_tier2": touched_tier2,
                "touched_presets": touched_presets,
                "touched_templates": touched_templates,
                "touched_filters": touched_filters,
                "touched_prompts": touched_prompts,
                "touched_policies": touched_policies,
            },
            store=store,
        )
        result = "imported-rebuild" if touched_tier2 else "imported"
        return _redirect_rag(
            "upload-archive-full" if archive_full else result,
            tab=dest_tab,
            saved=saved_count,
            skipped=skipped_count,
        )

    @router.get("/dashboard/admin/rag/export")
    async def admin_rag_export_assets(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        scope = (request.query_params.get("scope") or "all").strip().lower() or "all"
        if scope not in VALID_EXPORT_SCOPES:
            return _plain_error(400, "invalid export scope")
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(
            request, store
        )
        templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        zip_bytes, counts = await asyncio.to_thread(
            build_assets_export_zip,
            scope=scope,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
        )
        stamp = datetime.now(_UTC8).strftime("%Y%m%d-%H%M%S")
        filename = f"wechat-support-assets-{stamp}.zip"
        log_info(
            "rag",
            "assets.exported",
            f"管理员导出 Markdown 知识与规则资产包（scope={scope}，文件数 {sum(counts.values())}）",
            flow_stage="知识与规则 → 导出资产包",
            detail={"operator": principal.username, "scope": scope, "counts": counts},
            store=store,
        )
        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        return Response(content=zip_bytes, media_type="application/zip", headers=headers)

    @router.post("/dashboard/admin/rag/staged/delete")
    async def admin_rag_delete_staged(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        try:
            deleted = await asyncio.to_thread(delete_staged_markdown_file, staged_dir, filename)
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        return _redirect_rag("deleted" if deleted else "not-found", tab=safe_tab)

    @router.post("/dashboard/admin/rag/staged/delete-batch")
    async def admin_rag_delete_staged_batch(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        tab = (form.get("tab") or ["staged"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filenames:
            return _redirect_rag("batch-empty", tab=safe_tab)
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        try:
            deleted_count = await asyncio.to_thread(delete_staged_markdown_files, staged_dir, filenames)
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if deleted_count <= 0:
            return _redirect_rag("batch-empty", tab=safe_tab)
        return _redirect_rag("batch-deleted", tab=safe_tab, deleted=deleted_count)

    @router.post("/dashboard/admin/rag/staged/promote")
    async def admin_rag_promote_staged(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        target = form.get("target", "").strip().lower()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filename or target not in VALID_PROMOTE_TARGETS:
            return _redirect_rag("promote-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        catalog = _active_preset_catalog(request)
        promote_extra = _filter_supported_kwargs(
            manager.promote_staged_files,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        try:
            outcome = await asyncio.to_thread(
                manager.promote_staged_files,
                (filename,),
                target=target,
                actor=principal.username,
                store=store,
                preset_catalog=catalog,
                preset_llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **promote_extra,
            )
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if not outcome.ok:
            if any("manifest.json" in str(err) for err in outcome.errors):
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            return _redirect_rag("promote-empty", tab=safe_tab)
        dest_tab = "tier2" if target == "tier2" else ("background" if target == "background" else safe_tab)
        return _redirect_rag(f"promoted-{target}", tab=dest_tab, promoted=outcome.promoted_count)

    @router.post("/dashboard/admin/rag/staged/promote-batch")
    async def admin_rag_promote_staged_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        target = (form.get("target") or [""])[0].strip().lower()
        tab = (form.get("tab") or ["staged"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        if not filenames or target not in VALID_PROMOTE_TARGETS:
            return _redirect_rag("promote-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        catalog = _active_preset_catalog(request)
        promote_extra = _filter_supported_kwargs(
            manager.promote_staged_files,
            {
                "prompt_catalog": _active_prompt_catalog(request, store),
                "policy_catalog": _active_policy_catalog(request, store),
            },
        )
        try:
            outcome = await asyncio.to_thread(
                manager.promote_staged_files,
                filenames,
                target=target,
                actor=principal.username,
                store=store,
                preset_catalog=catalog,
                preset_llm_fn=_resolve_preset_llm_fn(request, preset_generator_llm_fn),
                **promote_extra,
            )
        except ArticleArchiveError:
            return _redirect_rag("manifest-corrupt", tab=safe_tab)
        if not outcome.ok:
            if any("manifest.json" in str(err) for err in outcome.errors):
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            return _redirect_rag("promote-empty", tab=safe_tab)
        dest_tab = "tier2" if target == "tier2" else ("background" if target == "background" else safe_tab)
        return _redirect_rag(f"promoted-{target}", tab=dest_tab, promoted=outcome.promoted_count)

    @router.post("/dashboard/admin/rag/dynamic/delete")
    async def admin_rag_delete_dynamic(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "all").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        deleted, _ = await asyncio.to_thread(
            manager.delete_dynamic_corpus_file,
            filename,
            actor=principal.username,
        )
        return _redirect_rag("dynamic-deleted" if deleted else "not-found", tab=safe_tab)

    @router.post("/dashboard/admin/rag/dynamic/delete-batch")
    async def admin_rag_delete_dynamic_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        tab = (form.get("tab") or ["all"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filenames:
            return _redirect_rag("dynamic-batch-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        deleted_count, _ = await asyncio.to_thread(
            manager.delete_dynamic_corpus_files,
            filenames,
            actor=principal.username,
        )
        if deleted_count <= 0:
            return _redirect_rag("dynamic-batch-empty", tab=safe_tab)
        return _redirect_rag("dynamic-batch-deleted", tab=safe_tab, deleted=deleted_count)

    @router.post("/dashboard/admin/rag/corpus/move")
    async def admin_rag_move_corpus(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        target = form.get("target", "").strip().lower()
        tab = form.get("tab", "all").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filename or target not in VALID_CORPUS_MOVE_TARGETS:
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        outcome = await asyncio.to_thread(
            manager.move_corpus_file,
            filename,
            target=target,
            actor=principal.username,
            store=store,
        )
        if not outcome.ok:
            if outcome.conflict_count > 0:
                return _redirect_rag("corpus-move-conflict", tab=safe_tab)
            if outcome.invalid_count > 0:
                return _redirect_rag("corpus-move-invalid", tab=safe_tab)
            return _redirect_rag("not-found", tab=safe_tab)
        dest_tab = safe_tab if safe_tab == "all" else ("tier2" if target == "tier2" else "background")
        return _redirect_rag(f"corpus-moved-{target}", tab=dest_tab, moved=outcome.moved_count)

    @router.post("/dashboard/admin/rag/corpus/move-batch")
    async def admin_rag_move_corpus_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=131072, max_fields=256)
        if form is None:
            return _plain_error(400, "invalid form")
        filenames = [name.strip() for name in (form.get("filename") or []) if name.strip()]
        target = (form.get("target") or [""])[0].strip().lower()
        tab = (form.get("tab") or ["all"])[0].strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "all"
        if not filenames or target not in VALID_CORPUS_MOVE_TARGETS:
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        outcome = await asyncio.to_thread(
            manager.move_corpus_files,
            filenames,
            target=target,
            actor=principal.username,
            store=store,
        )
        if not outcome.ok:
            if outcome.conflict_count > 0:
                return _redirect_rag("corpus-move-conflict", tab=safe_tab)
            if outcome.invalid_count > 0:
                return _redirect_rag("corpus-move-invalid", tab=safe_tab)
            return _redirect_rag("corpus-move-empty", tab=safe_tab)
        dest_tab = safe_tab if safe_tab == "all" else ("tier2" if target == "tier2" else "background")
        return _redirect_rag(
            f"corpus-moved-{target}",
            tab=dest_tab,
            moved=outcome.moved_count,
            skipped=(outcome.skipped_count if outcome.skipped_count > 0 else None),
        )

    @router.post("/dashboard/admin/rag/index/rebuild")
    async def admin_rag_rebuild_index(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        tab = (form.get("tab", "tier2") if form is not None else "tier2").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "tier2"
        store = _store_from_request(request)
        manager = _rag_promotion_manager_from_request(request, store)
        manager.trigger_index_rebuild(reason=f"manual:{principal.username}")
        return _redirect_rag("rebuild-started", tab=safe_tab)

    @router.get("/dashboard/admin/rag/staged/edit")
    async def admin_rag_edit_staged_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        filename = request.query_params.get("filename", "").strip()
        tab = request.query_params.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        loaded = await asyncio.to_thread(read_staged_markdown_file, staged_dir, filename)
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        clean_name, content = loaded
        main = (
            _compact_page_head(
                title="编辑暂存文档",
            )
            + render_staged_markdown_editor_page(
                filename=clean_name,
                markdown_content=content,
                return_tab=safe_tab,
                revision=markdown_edit_revision(content),
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑暂存文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/staged/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/staged/edit")
    async def admin_rag_edit_staged_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=2 * 1024 * 1024, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        filename = form.get("filename", "").strip()
        tab = form.get("tab", "staged").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "staged"
        action = form.get("action", "validate").strip().lower()
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        _, _, _, _, _, staged_dir = _rag_paths_from_request(request, store)
        clean_name = filename
        attempted_save = action == "save"
        edit_conflict = False
        save_error = ""
        if attempted_save:
            try:
                saved_ok, validation = await asyncio.to_thread(
                    save_edited_staged_markdown_file,
                    staged_dir,
                    filename,
                    markdown_content,
                    expected_revision=revision,
                )
            except MarkdownEditConflictError:
                edit_conflict = True
                validation = None
            except ArticleArchiveError:
                return _redirect_rag("manifest-corrupt", tab=safe_tab)
            except OSError:
                _LOGGER.exception("Failed to save staged Markdown")
                save_error = "保存失败，请稍后重试。"
                validation = None
            else:
                if saved_ok:
                    return _redirect_rag("edited", tab=safe_tab)
                if validation is None:
                    if not revision:
                        return _redirect_rag("not-found", tab=safe_tab)
                    edit_conflict = True
        else:
            loaded = await asyncio.to_thread(read_staged_markdown_file, staged_dir, filename)
            if loaded is None:
                return _redirect_rag("not-found", tab=safe_tab)
            clean_name = loaded[0]
            validation = await asyncio.to_thread(
                validate_staged_markdown,
                markdown_content,
                filename=clean_name,
            )

        main = (
            _compact_page_head(
                title="编辑暂存文档",
            )
            + render_notice_html(save_error, "error")
            + render_staged_markdown_editor_page(
                filename=clean_name,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                revision=revision,
                edit_conflict=edit_conflict,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑暂存文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/staged/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=500 if save_error else (409 if edit_conflict else 200),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/corpus/edit")
    async def admin_rag_edit_corpus_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        prefix = "9" if request.query_params.get("prefix", "0").strip().startswith("9") else "0"
        filename = request.query_params.get("filename", "").strip()
        default_tab = "background" if (prefix == "9" or filename.startswith("9.")) else "tier2"
        tab = request.query_params.get("tab", default_tab).strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else default_tab
        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, _, _, _, _ = _rag_paths_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            content = default_corpus_starter_markdown(
                prefix,
                default_source_url=branding.default_source_url,
            )
            page_title = "新建 9. 背景参考资料" if prefix == "9" else "新建 0. 向量检索文档"
            main = _compact_page_head(title=page_title) + render_corpus_markdown_editor_page(
                filename="",
                prefix=prefix,
                markdown_content=content,
                return_tab=safe_tab,
                create_mode=True,
                default_source_url=branding.default_source_url,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer=page_title,
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        loaded = await asyncio.to_thread(
            read_corpus_markdown_file,
            corpus_dir,
            dynamic_corpus_dir,
            filename,
        )
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        clean_name, content, is_dynamic = loaded
        doc_prefix = "9" if clean_name.startswith("9.") else "0"
        main = _compact_page_head(title="编辑语料文档") + render_corpus_markdown_editor_page(
            filename=clean_name,
            prefix=doc_prefix,
            markdown_content=content,
            return_tab=safe_tab,
            create_mode=False,
            revision=markdown_edit_revision(content, is_dynamic=is_dynamic),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑语料文档",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/corpus/edit?filename={quote(clean_name, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/corpus/edit")
    async def admin_rag_edit_corpus_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=2 * 1024 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        mode = form.get("mode", "edit").strip().lower()
        action = form.get("action", "validate").strip().lower()
        is_create = mode == "create" or action == "create"
        filename = form.get("filename", "").strip()
        prefix = "9" if (form.get("prefix", "0").strip().startswith("9") or filename.startswith("9.")) else "0"
        default_tab = "background" if prefix == "9" else "tier2"
        tab = form.get("tab", default_tab).strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else default_tab
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        corpus_dir, dynamic_corpus_dir, _, _, _, _ = _rag_paths_from_request(request, store)
        manager = _rag_promotion_manager_from_request(request, store)

        if not is_create and action != "save":
            loaded = await asyncio.to_thread(
                read_corpus_markdown_file,
                corpus_dir,
                dynamic_corpus_dir,
                filename,
            )
            if loaded is None:
                return _redirect_rag("not-found", tab=safe_tab)
            filename = loaded[0]
            prefix = "9" if filename.startswith("9.") else "0"

        validation = await asyncio.to_thread(
            validate_corpus_markdown,
            markdown_content,
            filename=filename,
            prefix=prefix,
        )
        attempted_save = action in {"save", "create"}
        status_code = 200 if validation.ok else 422
        edit_conflict = False

        if attempted_save and validation.ok:
            try:
                if is_create:
                    written_path, rebuild_triggered = await asyncio.to_thread(
                        manager.create_corpus_document,
                        prefix=prefix,
                        title=validation.title,
                        raw_markdown=validation.normalized_markdown,
                        actor=principal.username,
                        filename=filename or None,
                    )
                    log_info(
                        "rag",
                        "corpus.created",
                        f"管理员新建语料文档：{written_path.name}",
                        flow_stage="知识与规则 → 新建语料文档",
                        detail={
                            "operator": principal.username,
                            "filename": written_path.name,
                            "rebuild_triggered": rebuild_triggered,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "corpus-created-rebuild" if rebuild_triggered else "corpus-created",
                        tab=safe_tab,
                    )
                written_path, rebuild_triggered = await asyncio.to_thread(
                    manager.write_corpus_document,
                    filename,
                    validation.normalized_markdown,
                    actor=principal.username,
                    expected_revision=revision,
                )
                log_info(
                    "rag",
                    "corpus.updated",
                    f"管理员编辑保存语料文档：{written_path.name}",
                    flow_stage="知识与规则 → 更新语料文档",
                    detail={
                        "operator": principal.username,
                        "filename": written_path.name,
                        "rebuild_triggered": rebuild_triggered,
                    },
                    store=store,
                )
                return _redirect_rag(
                    "corpus-saved-rebuild" if rebuild_triggered else "corpus-saved",
                    tab=safe_tab,
                )
            except MarkdownEditConflictError:
                edit_conflict = True
                status_code = 409
            except (FileExistsError, ValueError, OSError) as exc:
                validation = dataclass_replace(
                    validation,
                    ok=False,
                    errors=validation.errors + (str(exc),),
                )
                status_code = 422

        page_title = (
            ("新建 9. 背景参考资料" if prefix == "9" else "新建 0. 向量检索文档")
            if is_create
            else "编辑语料文档"
        )
        main = _compact_page_head(title=page_title) + render_corpus_markdown_editor_page(
            filename=filename,
            prefix=prefix,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            revision=revision,
            edit_conflict=edit_conflict,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/presets/edit")
    async def admin_rag_edit_preset_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        preset_id = request.query_params.get("preset_id", "").strip()
        tab = request.query_params.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        store = _store_from_request(request)
        if mode == "create":
            main = _compact_page_head(title="新建标准答案卡片") + render_preset_markdown_editor_page(
                preset=None,
                markdown_content=default_preset_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定答案卡片",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )
        corpus_dir, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)
        loaded = await asyncio.to_thread(
            read_preset_markdown_by_id,
            corpus_dir,
            dynamic_presets_dir,
            preset_id,
        )
        if loaded is None:
            return _redirect_rag("not-found", tab=safe_tab)
        preset, content, _ = loaded
        main = (
            _compact_page_head(
                title="编辑标准答案卡片",
            )
            + render_preset_markdown_editor_page(
                preset=preset,
                markdown_content=content,
                return_tab=safe_tab,
                revision=markdown_edit_revision(content, is_dynamic=preset.is_dynamic),
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定答案卡片",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/presets/edit")
    async def admin_rag_edit_preset_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        mode = form.get("mode", "edit").strip().lower()
        preset_id = form.get("preset_id", "").strip()
        tab = form.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        action = form.get("action", "validate").strip().lower()
        is_create = mode == "create" or action == "create"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        corpus_dir, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)

        if is_create:
            eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
            try:
                cur_catalog = await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
            except Exception:
                cur_catalog = PresetCatalog([])
            attempted_save = action in {"create", "save"}
            if attempted_save:
                if dynamic_presets_dir is None:
                    return _redirect_rag("preset-no-dir", tab=safe_tab)
                async with preset_publish_lock:
                    try:
                        cur_catalog = await asyncio.to_thread(
                            PresetCatalog.from_corpus_dirs, eff_sp, eff_dp
                        )
                    except Exception:
                        cur_catalog = PresetCatalog([])
                    validation = await asyncio.to_thread(
                        validate_preset_for_create_or_import,
                        markdown_content,
                        catalog=cur_catalog,
                        allow_existing_id=False,
                        policy_catalog=_active_policy_catalog(request, store),
                    )
                    if validation.ok:
                        snapshot = await asyncio.to_thread(
                            snapshot_dynamic_preset_files,
                            dynamic_presets_dir,
                            validation.preset_id,
                        )
                        written_path: Path | None = None
                        try:
                            written_path = await asyncio.to_thread(
                                write_dynamic_preset,
                                dynamic_presets_dir,
                                preset_id=validation.preset_id,
                                title=validation.title,
                                aliases=validation.aliases,
                                applicability=validation.applicability,
                                body=validation.body,
                            )
                            await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                            responder = _responder_from_request(request)
                            if responder is not None and hasattr(responder, "reload_presets"):
                                await asyncio.to_thread(responder.reload_presets)
                        except (ValueError, OSError) as exc:
                            try:
                                await asyncio.to_thread(
                                    restore_dynamic_preset_files,
                                    dynamic_presets_dir,
                                    validation.preset_id,
                                    snapshot,
                                    written_path,
                                )
                            except OSError:
                                pass
                            err_msg = (
                                "新建后检测到预设卡片 ID 或触发别名冲突，已自动回滚，请修改后重试。"
                                if isinstance(exc, ValueError)
                                else "写入或重载动态预设目录时发生磁盘异常，已自动回滚。"
                            )
                            validation = dataclass_replace(
                                validation,
                                ok=False,
                                errors=validation.errors + (err_msg,),
                            )
                        else:
                            log_info(
                                "rag",
                                "preset.created",
                                f"管理员直接新建标准答案卡片：{validation.preset_id}（{validation.title}）",
                                flow_stage="知识与规则 → 新建标准卡片",
                                detail={
                                    "operator": principal.username,
                                    "preset_id": validation.preset_id,
                                    "title": validation.title,
                                },
                                store=store,
                            )
                            return _redirect_rag("preset-created", tab=safe_tab)
                status_code = 422
            else:
                validation = await asyncio.to_thread(
                    validate_preset_for_create_or_import,
                    markdown_content,
                    catalog=cur_catalog,
                    allow_existing_id=False,
                    policy_catalog=_active_policy_catalog(request, store),
                )
                status_code = 200 if validation.ok else 422

            main = _compact_page_head(title="新建标准答案卡片") + render_preset_markdown_editor_page(
                preset=None,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定答案卡片",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                status_code=status_code,
                headers=_PAGE_SECURITY_HEADERS,
            )

        if not preset_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action == "save"
        validation = None
        status_code = 200
        if attempted_save:
            if dynamic_presets_dir is None:
                return _redirect_rag("preset-no-dir", tab=safe_tab)
            reload_presets = getattr(_responder_from_request(request), "reload_presets", None)
            try:
                async with preset_publish_lock:
                    saved_ok, validation = await asyncio.to_thread(
                        save_edited_preset_markdown,
                        corpus_dir=corpus_dir,
                        dynamic_presets_dir=dynamic_presets_dir,
                        preset_id=preset_id,
                        raw_markdown=markdown_content,
                        expected_revision=revision,
                        policy_catalog=_active_policy_catalog(request, store),
                        reload_presets=reload_presets,
                    )
            except MarkdownEditConflictError:
                status_code = 409
            except OSError:
                status_code = 500
            else:
                if saved_ok:
                    return _redirect_rag("preset-saved", tab=safe_tab)
                status_code = 422

        loaded = await asyncio.to_thread(
            read_preset_markdown_by_id, corpus_dir, dynamic_presets_dir, preset_id
        )
        preset = loaded[0] if loaded is not None else None
        if not attempted_save:
            if loaded is None:
                status_code = 409
            else:
                validation = await asyncio.to_thread(
                    validate_preset_markdown,
                    markdown_content,
                    expected_preset_id=preset_id,
                    catalog=loaded[2],
                    policy_catalog=_active_policy_catalog(request, store),
                )
                status_code = 200 if validation.ok else 422

        main = (
            _compact_page_head(
                title="编辑标准答案卡片",
            )
            + render_preset_markdown_editor_page(
                preset=preset,
                markdown_content=markdown_content,
                return_tab=safe_tab,
                validation=validation,
                attempted_save=attempted_save,
                asset_id=preset_id,
                revision=revision,
                edit_conflict=status_code == 409,
                save_error=status_code == 500,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定答案卡片",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/presets/edit?preset_id={quote(preset_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/presets/delete")
    async def admin_rag_delete_preset(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        preset_id = form.get("preset_id", "").strip()
        tab = form.get("tab", "presets").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "presets"
        store = _store_from_request(request)
        _, _, dynamic_presets_dir, _, _, _ = _rag_paths_from_request(request, store)
        if dynamic_presets_dir is None:
            return _redirect_rag("preset-no-dir", tab=safe_tab)
        if not preset_id:
            return _redirect_rag("not-found", tab=safe_tab)

        async with preset_publish_lock:
            snapshot = await asyncio.to_thread(
                snapshot_dynamic_preset_files,
                dynamic_presets_dir,
                preset_id,
            )
            deleted_paths = await asyncio.to_thread(
                delete_dynamic_preset,
                dynamic_presets_dir,
                preset_id,
            )
            if not deleted_paths:
                return _redirect_rag("not-found", tab=safe_tab)
            try:
                responder = _responder_from_request(request)
                if responder is not None and hasattr(responder, "reload_presets"):
                    await asyncio.to_thread(responder.reload_presets)
            except (ValueError, OSError):
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_presets_dir,
                        preset_id,
                        snapshot,
                    )
                except OSError:
                    pass
                return _redirect_rag("preset-delete-failed", tab=safe_tab)
            log_info(
                "rag",
                "preset.deleted",
                f"管理员移除标准答案卡片：{preset_id}",
                flow_stage="知识与规则 → 移除标准卡片",
                detail={
                    "operator": principal.username,
                    "preset_id": preset_id,
                    "deleted_files": [p.name for p in deleted_paths],
                },
                store=store,
            )
        return _redirect_rag("preset-deleted", tab=safe_tab)

    @router.get("/dashboard/admin/rag/templates/edit")
    async def admin_rag_edit_template_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        template_id = request.query_params.get("template_id", "").strip()
        tab = request.query_params.get("tab", "templates").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "templates"
        store = _store_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义固定模板") + render_template_markdown_editor_page(
                template=None,
                markdown_content=default_template_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建固定回复模板",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
        doc = catalog.get(template_id)
        if doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        main = _compact_page_head(title="编辑固定回复模板") + render_template_markdown_editor_page(
            template=doc,
            markdown_content=doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(doc.raw_markdown, is_dynamic=doc.source_path is not None),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑固定回复模板",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/templates/edit?template_id={quote(doc.template_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/templates/edit")
    async def admin_rag_edit_template_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        template_id = form.get("template_id", "").strip()
        tab = form.get("tab", "templates").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "templates"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        responder = _responder_from_request(request)

        if action == "reset":
            clean_id = template_id.lower()
            if clean_id not in REQUIRED_SYSTEM_TEMPLATE_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with templates_lock:
                await asyncio.to_thread(reset_system_template_to_default, templates_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
                if clean_id in EDITABLE_BUILTIN_TEMPLATE_IDS and store is not None:
                    await asyncio.to_thread(store.reset_builtin_template_override, clean_id)
                    if responder is not None and hasattr(responder, "reload_builtin_templates"):
                        await asyncio.to_thread(responder.reload_builtin_templates)
            log_info(
                "rag",
                "template.reset",
                f"管理员恢复系统固定模板为默认文案：{clean_id}",
                flow_stage="知识与规则 → 恢复固定模板默认",
                detail={"operator": principal.username, "template_id": clean_id},
                store=store,
            )
            return _redirect_rag("template-reset", tab=safe_tab)

        if action == "delete":
            async with templates_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_template_file, templates_dir, template_id
                )
                if not ok_del:
                    if reason == "system_template_protected":
                        return _redirect_rag("template-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
            log_info(
                "rag",
                "template.deleted",
                f"管理员移除自定义固定模板：{template_id}",
                flow_stage="知识与规则 → 移除自定义模板",
                detail={"operator": principal.username, "template_id": template_id},
                store=store,
            )
            return _redirect_rag("template-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not template_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        try:
            async with templates_lock if attempted_save else nullcontext():
                catalog = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                existing_doc = None if is_create else catalog.get(template_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.template_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_template_markdown,
                        markdown_content,
                        expected_template_id=expected_id,
                        existing_ids={d.template_id for d in catalog.templates} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_template_markdown,
                        templates_dir,
                        markdown_content,
                        expected_template_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_templates"):
                        await asyncio.to_thread(responder.reload_templates)
                    if validation.template_id in EDITABLE_BUILTIN_TEMPLATE_IDS and store is not None:
                        spec = SYSTEM_TEMPLATE_MAP.get(validation.template_id)
                        if spec is not None and validation.body == spec.default_body:
                            await asyncio.to_thread(
                                store.reset_builtin_template_override, validation.template_id
                            )
                        else:
                            await asyncio.to_thread(
                                store.set_builtin_template_override,
                                validation.template_id,
                                validation.body,
                                operator_username=principal.username,
                            )
                        if responder is not None and hasattr(responder, "reload_builtin_templates"):
                            await asyncio.to_thread(responder.reload_builtin_templates)
                    log_info(
                        "rag",
                        "template.updated",
                        f"管理员{'新建' if is_create else '更新'}固定回复模板：{validation.template_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存固定模板",
                        detail={
                            "operator": principal.username,
                            "template_id": validation.template_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "template-created" if is_create else "template-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        page_title = "新建自定义固定模板" if is_create else "编辑固定回复模板"
        main = _compact_page_head(title=page_title) + render_template_markdown_editor_page(
            template=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=template_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/filters/edit")
    async def admin_rag_edit_filter_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        rule_id = request.query_params.get("rule_id", "").strip()
        tab = request.query_params.get("tab", "filters").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建消息过滤规则") + render_filter_rule_editor_page(
                rule=None,
                markdown_content=default_filter_rule_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建过滤规则",
                    script=RAG_DRAWER_SCRIPT,
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=_site_branding_from_request(request, store),
                ),
                headers=_RAG_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
        rule_doc = catalog.get(rule_id)
        if rule_doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        seed_ids = (
            frozenset(
                d.rule_id for d in FilterRuleCatalog.from_dir(seed_assets_dir / "filters").rules
            )
            if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir()
            else REQUIRED_SYSTEM_FILTER_RULE_IDS
        )
        main = _compact_page_head(title="编辑消息过滤规则") + render_filter_rule_editor_page(
            rule=rule_doc,
            markdown_content=rule_doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(rule_doc.raw_markdown, is_dynamic=rule_doc.source_path is not None),
            is_seed_rule=(rule_doc.rule_id in seed_ids),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑过滤规则",
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/filters/edit?rule_id={quote(rule_doc.rule_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/filters/edit")
    async def admin_rag_edit_filter_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=256 * 1024, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        rule_id = form.get("rule_id", "").strip()
        tab = form.get("tab", "filters").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")
        skip_regression = form.get("skip_regression", "").strip().lower() in {"1", "true", "on", "yes"}

        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        eval_cases_path = _eval_cases_path_from_request(request)
        responder = _responder_from_request(request)

        def _regression_fn(preview_catalog: FilterRuleCatalog) -> list[dict[str, Any]]:
            return run_filter_eval_regression(preview_catalog, eval_cases_path=eval_cases_path)

        if action == "toggle":
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                cur_cat = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
                target_doc = cur_cat.get(rule_id)
                if target_doc is None:
                    return _redirect_rag("not-found", tab=safe_tab)
                use_reg = (not skip_regression) and (target_doc.category in HIGH_RISK_FILTER_CATEGORIES)
                try:
                    ok_tog, new_enabled, err_msg = await asyncio.to_thread(
                        toggle_filter_rule_enabled,
                        filters_dir,
                        rule_id,
                        regression_check_fn=(_regression_fn if use_reg else None),
                    )
                except FilterEvalUnavailable:
                    return _redirect_rag("filter-regression-unavailable", tab=safe_tab)
                if not ok_tog:
                    if "regression_failed" in err_msg:
                        return _redirect_rag("filter-regression-blocked", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.toggled",
                f"管理员{'启用' if new_enabled else '停用'}过滤规则：{rule_id}",
                flow_stage="知识与规则 → 切换过滤规则状态",
                detail={"operator": principal.username, "rule_id": rule_id, "enabled": new_enabled},
                store=store,
            )
            return _redirect_rag(
                "filter-toggled-on" if new_enabled else "filter-toggled-off",
                tab=safe_tab,
            )

        if action == "reset":
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                written: Path | None = None
                if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir():
                    written = await asyncio.to_thread(
                        reset_filter_rule_to_default,
                        filters_dir,
                        seed_assets_dir / "filters",
                        rule_id,
                    )
                if written is None:
                    default_doc = FilterRuleCatalog.default().get(rule_id)
                    if default_doc is not None:
                        ok_r, _, written = await asyncio.to_thread(
                            save_filter_rule_markdown,
                            filters_dir,
                            default_doc.raw_markdown,
                            expected_rule_id=default_doc.rule_id,
                            allow_overwrite=True,
                        )
                        if not ok_r:
                            written = None
                if written is None:
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.reset",
                f"管理员恢复过滤规则为默认配置：{rule_id}",
                flow_stage="知识与规则 → 恢复过滤规则默认",
                detail={"operator": principal.username, "rule_id": rule_id},
                store=store,
            )
            return _redirect_rag("filter-reset", tab=safe_tab)

        if action == "delete":
            if rule_id in REQUIRED_SYSTEM_FILTER_RULE_IDS:
                return _redirect_rag("filter-protected", tab=safe_tab)
            async with filters_lock:
                await asyncio.to_thread(
                    ensure_filters_dir_initialized,
                    filters_dir,
                    seed_assets_dir=seed_assets_dir,
                )
                deleted_ok = await asyncio.to_thread(delete_filter_rule_file, filters_dir, rule_id)
                if not deleted_ok:
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_filter_rules"):
                    await asyncio.to_thread(responder.reload_filter_rules)
            log_info(
                "rag",
                "filter_rule.deleted",
                f"管理员移除过滤规则：{rule_id}",
                flow_stage="知识与规则 → 移除过滤规则",
                detail={"operator": principal.username, "rule_id": rule_id},
                store=store,
            )
            return _redirect_rag("filter-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not rule_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        regression_error = ""
        validation = None
        existing_rule = None
        try:
            async with filters_lock if attempted_save else nullcontext():
                cur_catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
                existing_rule = None if is_create else cur_catalog.get(rule_id)
                if not is_create and (
                    existing_rule is None
                    or (attempted_save and markdown_edit_revision(
                        existing_rule.raw_markdown, is_dynamic=existing_rule.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_rule.rule_id if existing_rule is not None else None
                existing_ids = {d.rule_id for d in cur_catalog.rules} if is_create else set()
                validation = await asyncio.to_thread(
                    validate_filter_rule_markdown,
                    markdown_content,
                    expected_rule_id=expected_id,
                    existing_ids=existing_ids,
                    allow_overwrite=not is_create,
                )
                should_gate = not skip_regression and (
                    validation.category in HIGH_RISK_FILTER_CATEGORIES
                    or (existing_rule is not None and existing_rule.category in HIGH_RISK_FILTER_CATEGORIES)
                )
                if attempted_save:
                    await asyncio.to_thread(
                        ensure_filters_dir_initialized, filters_dir, seed_assets_dir=seed_assets_dir
                    )
                    try:
                        ok_save, validation, _ = await asyncio.to_thread(
                            save_filter_rule_markdown,
                            filters_dir,
                            markdown_content,
                            expected_rule_id=expected_id,
                            allow_overwrite=not is_create,
                            regression_check_fn=_regression_fn if should_gate else None,
                        )
                    except FilterEvalUnavailable as exc:
                        ok_save, regression_error = False, str(exc)
                    if ok_save:
                        if responder is not None and hasattr(responder, "reload_filter_rules"):
                            await asyncio.to_thread(responder.reload_filter_rules)
                        log_info(
                            "rag",
                            "filter_rule.updated",
                            f"管理员{'新建' if is_create else '更新'}过滤规则：{validation.rule_id}（{validation.title}）",
                            flow_stage="知识与规则 → 保存过滤规则",
                            detail={
                                "operator": principal.username,
                                "rule_id": validation.rule_id,
                                "category": validation.category,
                                "is_create": is_create,
                                "skip_regression": skip_regression,
                            },
                            store=store,
                        )
                        return _redirect_rag(
                            "filter-created" if is_create else "filter-saved",
                            tab=safe_tab,
                        )
                    status_code = 422
                else:
                    if validation.ok and validation.document is not None and should_gate:
                        preview_cat = cur_catalog.with_draft_override(validation.document)
                        try:
                            reg_fails = await asyncio.to_thread(_regression_fn, preview_cat)
                        except FilterEvalUnavailable as exc:
                            regression_error = str(exc)
                        else:
                            if reg_fails:
                                validation = dataclass_replace(
                                    validation,
                                    ok=False,
                                    errors=validation.errors + tuple(
                                        f"regression_failed:{f.get('case_id')}:{f.get('reason')}"
                                        for f in reg_fails
                                    ),
                                    regression_failures=tuple(reg_fails),
                                )
                    status_code = 200 if validation.ok and not regression_error else 422
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        seed_ids = (
            frozenset(
                d.rule_id for d in FilterRuleCatalog.from_dir(seed_assets_dir / "filters").rules
            )
            if seed_assets_dir is not None and (seed_assets_dir / "filters").is_dir()
            else REQUIRED_SYSTEM_FILTER_RULE_IDS
        )

        page_title = "新建消息过滤规则" if is_create else "编辑消息过滤规则"
        main = _compact_page_head(title=page_title) + render_filter_rule_editor_page(
            rule=existing_rule,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            regression_error=regression_error,
            attempted_save=attempted_save,
            create_mode=is_create,
            is_seed_rule=(existing_rule is not None and existing_rule.rule_id in seed_ids),
            asset_id=rule_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/filters/test")
    async def admin_rag_test_filter_message(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")

        content_type = (request.headers.get("content-type") or "").strip().lower()
        sample_text = ""
        draft_markdown = ""
        msg_type = "text"
        event = ""
        tab = "filters"
        if content_type.startswith("application/json"):
            raw_chunks = bytearray()
            async for chunk in request.stream():
                if len(raw_chunks) + len(chunk) > 256 * 1024:
                    return _plain_error(413, "payload too large")
                raw_chunks.extend(chunk)
            try:
                parsed_json = json.loads(raw_chunks.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return _plain_error(400, "invalid json payload")
            if not isinstance(parsed_json, dict):
                return _plain_error(400, "invalid json payload")
            sample_text = str(parsed_json.get("sample_text") or parsed_json.get("text") or "")
            draft_markdown = str(parsed_json.get("draft_markdown") or "")
            msg_type = str(parsed_json.get("msg_type") or "text").strip() or "text"
            event = str(parsed_json.get("event") or "").strip()
            tab = str(parsed_json.get("tab") or "filters").strip().lower()
        else:
            form = await _read_form(request, max_bytes=256 * 1024, max_fields=12)
            if form is None:
                return _plain_error(400, "invalid form")
            sample_text = form.get("sample_text") or form.get("text") or ""
            draft_markdown = form.get("draft_markdown") or ""
            msg_type = form.get("msg_type", "text").strip() or "text"
            event = form.get("event", "").strip()
            tab = form.get("tab", "filters").strip().lower()

        safe_tab = tab if tab in VALID_RAG_TABS else "filters"
        store = _store_from_request(request)
        _, filters_dir, seed_assets_dir = _extra_asset_paths_from_request(request, store)
        responder = _responder_from_request(request)
        get_cat_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
        if callable(get_cat_fn):
            active_catalog = await asyncio.to_thread(get_cat_fn)
        else:
            active_catalog = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)

        test_result = await asyncio.to_thread(
            test_filter_message,
            sample_text,
            catalog=active_catalog,
            draft_markdown=draft_markdown,
            msg_type=msg_type,
            event=event,
        )

        accept_hdr = (request.headers.get("accept") or "").lower()
        xrw_hdr = (request.headers.get("x-requested-with") or "").lower()
        if "application/json" in accept_hdr or xrw_hdr == "fetch" or content_type.startswith("application/json"):
            return JSONResponse(test_result, headers=_SECURITY_HEADERS)

        corpus_dir, dynamic_corpus_dir, dynamic_presets_dir, active_index_dir, _, staged_dir = (
            _rag_paths_from_request(request, store)
        )
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        manager = _rag_promotion_manager_from_request(request, store)
        inventory = await asyncio.to_thread(
            load_rag_document_inventory,
            corpus_dir=corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            dynamic_presets_dir=dynamic_presets_dir,
            index_dir=active_index_dir,
            staged_dir=staged_dir,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            prompts_dir=prompts_dir,
            policies_dir=policies_dir,
            seed_assets_dir=seed_assets_dir,
        )
        main = _compact_page_head(title="RAG 文档与知识卡片") + render_admin_rag_page(
            inventory,
            active_tab=safe_tab,
            rebuild_status=manager.get_rebuild_status(),
            filter_test_result=test_result,
            filter_test_sample=sample_text,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="RAG 文档库",
                script=RAG_DRAWER_SCRIPT,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag?tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_RAG_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/prompts/edit")
    async def admin_rag_edit_prompt_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        prompt_id = request.query_params.get("prompt_id", "").strip()
        tab = request.query_params.get("tab", "prompts").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "prompts"
        store = _store_from_request(request)
        prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义 LLM 提示词") + render_prompt_markdown_editor_page(
                prompt=None,
                markdown_content=default_prompt_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建 LLM 提示词",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        is_base = prompt_id == BASE_CONTEXT_FILENAME
        if is_base:
            doc = None
            try:
                content, revision = await asyncio.to_thread(_base_context_for_edit, prompts_dir / BASE_CONTEXT_FILENAME)
            except (OSError, UnicodeError):
                return _plain_error(500, "无法读取馆内常识（BASE.md）。")
        else:
            catalog = await asyncio.to_thread(PromptCatalog.from_dir, prompts_dir)
            doc = catalog.get(prompt_id)
            if doc is None:
                return _redirect_rag("not-found", tab=safe_tab)
            content = doc.raw_markdown
            revision = markdown_edit_revision(content, is_dynamic=doc.source_path is not None)
        page_title = "编辑馆内常识" if is_base else "编辑 LLM 提示词"
        main = _compact_page_head(title=page_title) + render_prompt_markdown_editor_page(
            prompt=doc,
            asset_id=prompt_id,
            markdown_content=content,
            return_tab=safe_tab,
            revision=revision,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/prompts/edit?prompt_id={quote(prompt_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/prompts/edit")
    async def admin_rag_edit_prompt_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        prompt_id = form.get("prompt_id", "").strip()
        tab = form.get("tab", "prompts").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "prompts"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        prompts_dir, _ = _prompt_policy_dirs_from_request(request, store)
        responder = _responder_from_request(request)
        is_base = prompt_id == BASE_CONTEXT_FILENAME
        if is_base and (action != "save" or mode != "edit"):
            return _plain_error(400, "馆内常识只支持保存。")

        if action == "reset":
            clean_id = prompt_id.lower()
            if clean_id not in REQUIRED_SYSTEM_PROMPT_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with prompts_lock:
                await asyncio.to_thread(reset_system_prompt_to_default, prompts_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_prompts"):
                    await asyncio.to_thread(responder.reload_prompts)
            log_info(
                "rag",
                "prompt.reset",
                f"管理员恢复系统必需提示词为默认配置：{clean_id}",
                flow_stage="知识与规则 → 恢复提示词默认",
                detail={"operator": principal.username, "prompt_id": clean_id},
                store=store,
            )
            return _redirect_rag("prompt-reset", tab=safe_tab)

        if action == "delete":
            async with prompts_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_prompt_file, prompts_dir, prompt_id
                )
                if not ok_del:
                    if reason == "system_prompt_protected":
                        return _redirect_rag("prompt-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_prompts"):
                    await asyncio.to_thread(responder.reload_prompts)
            log_info(
                "rag",
                "prompt.deleted",
                f"管理员移除自定义 LLM 提示词：{prompt_id}",
                flow_stage="知识与规则 → 移除自定义提示词",
                detail={"operator": principal.username, "prompt_id": prompt_id},
                store=store,
            )
            return _redirect_rag("prompt-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not prompt_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        base_error = ""
        try:
            async with prompts_lock if attempted_save else nullcontext():
                if is_base:
                    path = prompts_dir / BASE_CONTEXT_FILENAME
                    _, current_revision = await asyncio.to_thread(_base_context_for_edit, path)
                    if revision != current_revision:
                        raise MarkdownEditConflictError
                    body = markdown_content.lstrip("\ufeff").strip()
                    if not body or len(body) > MAX_PROMPT_BODY_CHARS:
                        raise _BaseContextValidationError(f"馆内常识须为 1 至 {MAX_PROMPT_BODY_CHARS:,} 字。")
                    await asyncio.to_thread(atomic_write_text, path, body + "\n", mode=0o600, dir_mode=0o700)
                    if responder is not None and hasattr(responder, "reload_prompts"):
                        await asyncio.to_thread(responder.reload_prompts)
                    log_info(
                        "rag", "prompt.base_context_updated", "管理员更新馆内常识（BASE.md）",
                        flow_stage="知识与规则 → 保存馆内常识",
                        detail={"operator": principal.username}, store=store,
                    )
                    return _redirect_rag("base-context-saved", tab=safe_tab)
                catalog = await asyncio.to_thread(PromptCatalog.from_dir, prompts_dir)
                existing_doc = None if is_create else catalog.get(prompt_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.prompt_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_prompt_markdown,
                        markdown_content,
                        expected_prompt_id=expected_id,
                        existing_ids={d.prompt_id for d in catalog.prompts} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_prompt_markdown,
                        prompts_dir,
                        markdown_content,
                        expected_prompt_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_prompts"):
                        await asyncio.to_thread(responder.reload_prompts)
                    event_name = "prompt.created" if is_create else "prompt.updated"
                    log_info(
                        "rag",
                        event_name,
                        f"管理员{'新建' if is_create else '更新'} LLM 提示词：{validation.prompt_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存 LLM 提示词",
                        detail={
                            "operator": principal.username,
                            "prompt_id": validation.prompt_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "prompt-created" if is_create else "prompt-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except _BaseContextValidationError as exc:
            base_error = str(exc)
            status_code = 422
        except (OSError, ValueError):
            status_code = 500

        page_title = "编辑馆内常识" if is_base else ("新建自定义 LLM 提示词" if is_create else "编辑 LLM 提示词")
        main = _compact_page_head(title=page_title) + render_prompt_markdown_editor_page(
            prompt=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=prompt_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
            base_error=base_error,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/rag/policies/edit")
    async def admin_rag_edit_policy_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        mode = request.query_params.get("mode", "edit").strip().lower()
        policy_id = request.query_params.get("policy_id", "").strip()
        tab = request.query_params.get("tab", "policies").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "policies"
        store = _store_from_request(request)
        _, policies_dir = _prompt_policy_dirs_from_request(request, store)
        branding = _site_branding_from_request(request, store)

        if mode == "create":
            main = _compact_page_head(title="新建自定义策略规则") + render_policy_markdown_editor_page(
                policy=None,
                markdown_content=default_policy_starter_markdown(),
                return_tab=safe_tab,
                create_mode=True,
            )
            return _response(
                _page_frame(
                    principal=principal,
                    active="rag",
                    main=main,
                    footer="新建策略规则",
                    extra_css=RAG_DOCS_EXTRA_CSS,
                    theme=_theme_from_request(request),
                    current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                    open_case_counts=_open_case_counts(store),
                    site_branding=branding,
                ),
                headers=_PAGE_SECURITY_HEADERS,
            )

        catalog = await asyncio.to_thread(PolicyCatalog.from_dir, policies_dir)
        doc = catalog.get(policy_id)
        if doc is None:
            return _redirect_rag("not-found", tab=safe_tab)
        main = _compact_page_head(title="编辑策略规则") + render_policy_markdown_editor_page(
            policy=doc,
            markdown_content=doc.raw_markdown,
            return_tab=safe_tab,
            revision=markdown_edit_revision(doc.raw_markdown, is_dynamic=doc.source_path is not None),
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer="编辑策略规则",
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=f"/dashboard/admin/rag/policies/edit?policy_id={quote(doc.policy_id, safe='')}&tab={safe_tab}",
                open_case_counts=_open_case_counts(store),
                site_branding=branding,
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/rag/policies/edit")
    async def admin_rag_edit_policy_submit(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=256 * 1024, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        action = form.get("action", "validate").strip().lower()
        mode = form.get("mode", "edit").strip().lower()
        policy_id = form.get("policy_id", "").strip()
        tab = form.get("tab", "policies").strip().lower()
        safe_tab = tab if tab in VALID_RAG_TABS else "policies"
        markdown_content = form.get("markdown_content", "")
        revision = form.get("revision", "")

        store = _store_from_request(request)
        _, policies_dir = _prompt_policy_dirs_from_request(request, store)
        responder = _responder_from_request(request)

        if action == "reset":
            clean_id = policy_id.lower()
            if clean_id not in REQUIRED_SYSTEM_POLICY_IDS:
                return _redirect_rag("not-found", tab=safe_tab)
            async with policies_lock:
                await asyncio.to_thread(reset_system_policy_to_default, policies_dir, clean_id)
                if responder is not None and hasattr(responder, "reload_policies"):
                    await asyncio.to_thread(responder.reload_policies)
            log_info(
                "rag",
                "policy.reset",
                f"管理员恢复系统必需策略规则为默认配置：{clean_id}",
                flow_stage="知识与规则 → 恢复策略规则默认",
                detail={"operator": principal.username, "policy_id": clean_id},
                store=store,
            )
            return _redirect_rag("policy-reset", tab=safe_tab)

        if action == "delete":
            async with policies_lock:
                ok_del, reason = await asyncio.to_thread(
                    delete_policy_file, policies_dir, policy_id
                )
                if not ok_del:
                    if reason == "system_policy_protected":
                        return _redirect_rag("policy-protected", tab=safe_tab)
                    return _redirect_rag("not-found", tab=safe_tab)
                if responder is not None and hasattr(responder, "reload_policies"):
                    await asyncio.to_thread(responder.reload_policies)
            log_info(
                "rag",
                "policy.deleted",
                f"管理员移除自定义策略规则：{policy_id}",
                flow_stage="知识与规则 → 移除自定义策略",
                detail={"operator": principal.username, "policy_id": policy_id},
                store=store,
            )
            return _redirect_rag("policy-deleted", tab=safe_tab)

        is_create = mode == "create" or action == "create"
        if not is_create and not policy_id:
            return _redirect_rag("not-found", tab=safe_tab)
        attempted_save = action in {"save", "create"}
        validation = None
        existing_doc = None
        try:
            async with policies_lock if attempted_save else nullcontext():
                catalog = await asyncio.to_thread(PolicyCatalog.from_dir, policies_dir)
                existing_doc = None if is_create else catalog.get(policy_id)
                if not is_create and (
                    existing_doc is None
                    or (attempted_save and markdown_edit_revision(
                        existing_doc.raw_markdown, is_dynamic=existing_doc.source_path is not None
                    ) != revision)
                ):
                    raise MarkdownEditConflictError
                expected_id = existing_doc.policy_id if existing_doc is not None else None
                if not attempted_save:
                    validation = await asyncio.to_thread(
                        validate_policy_markdown,
                        markdown_content,
                        expected_policy_id=expected_id,
                        existing_ids={d.policy_id for d in catalog.policies} if is_create else set(),
                        allow_overwrite=not is_create,
                    )
                    status_code = 200 if validation.ok else 422
                else:
                    ok_save, validation, _ = await asyncio.to_thread(
                        save_policy_markdown,
                        policies_dir,
                        markdown_content,
                        expected_policy_id=expected_id,
                        allow_overwrite=not is_create,
                    )
                    status_code = 422
                if attempted_save and ok_save:
                    if responder is not None and hasattr(responder, "reload_policies"):
                        await asyncio.to_thread(responder.reload_policies)
                    event_name = "policy.created" if is_create else "policy.updated"
                    log_info(
                        "rag",
                        event_name,
                        f"管理员{'新建' if is_create else '更新'}策略规则：{validation.policy_id}（{validation.title}）",
                        flow_stage="知识与规则 → 保存策略规则",
                        detail={
                            "operator": principal.username,
                            "policy_id": validation.policy_id,
                            "is_create": is_create,
                        },
                        store=store,
                    )
                    return _redirect_rag(
                        "policy-created" if is_create else "policy-saved",
                        tab=safe_tab,
                    )
        except MarkdownEditConflictError:
            status_code = 409
        except (OSError, ValueError):
            status_code = 500

        page_title = "新建自定义策略规则" if is_create else "编辑策略规则"
        main = _compact_page_head(title=page_title) + render_policy_markdown_editor_page(
            policy=existing_doc,
            markdown_content=markdown_content,
            return_tab=safe_tab,
            validation=validation,
            attempted_save=attempted_save,
            create_mode=is_create,
            asset_id=policy_id,
            revision=revision,
            edit_conflict=status_code == 409,
            save_error=status_code == 500,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="rag",
                main=main,
                footer=page_title,
                extra_css=RAG_DOCS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/rag"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=status_code,
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/monitor")
    async def admin_monitor_page(request: Request) -> Response:
        principal, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(monitor.get_dashboard_payload)
        filter_mode = (
            "abnormal"
            if request.query_params.get("filter", "").strip().lower() == "abnormal"
            else "all"
        )
        notice, notice_kind = _monitor_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="API 与服务运行监控",
            )
            + render_admin_monitor_page(
                payload,
                notice=notice,
                notice_kind=notice_kind,
                filter_mode=filter_mode,
                can_probe=principal.is_admin,
            )
        )
        store_for_monitor = _store_from_request(request)
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store_for_monitor
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="monitor",
                main=main,
                footer="服务监控",
                script=MONITOR_SCRIPT,
                extra_css=MONITOR_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/monitor"),
                open_case_counts=_open_case_counts(store_for_monitor, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store_for_monitor),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store_for_monitor),
            ),
            headers=_MONITOR_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/admin/monitor/probe")
    async def admin_monitor_probe(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")

        service_key = form.get("service_key", "all").strip()
        mode = "deep" if form.get("mode", "light").strip().lower() == "deep" else "light"
        filter_mode = "abnormal" if form.get("filter", "").strip().lower() == "abnormal" else ""

        try:
            if service_key == "all":
                results = await monitor.probe_all(mode=mode)
                has_issue = any(item.get("status") in {"down", "degraded"} for item in results)
                return _redirect_monitor(
                    "probed-warn" if has_issue else "probed-all",
                    mode=mode,
                    filter_mode=filter_mode,
                )
            if service_key == "ai_all":
                results = await monitor.probe_all(mode="deep", service_keys=AI_DEEP_SERVICE_KEYS)
                has_issue = any(item.get("status") in {"down", "degraded"} for item in results)
                return _redirect_monitor(
                    "probed-warn" if has_issue else "probed-ai",
                    mode="deep",
                    filter_mode=filter_mode,
                )
            if service_key not in BUILTIN_SERVICE_KEYS:
                return _redirect_monitor("invalid-service", filter_mode=filter_mode)
            spec = SERVICE_SPECS_BY_KEY[service_key]
            effective_mode = mode if spec.supports_deep else "light"
            item = await monitor.probe_one(service_key, mode=effective_mode)
            has_issue = item.get("status") in {"down", "degraded"}
            return _redirect_monitor(
                "probed-warn" if has_issue else "probed-one",
                service_key=service_key,
                mode=effective_mode,
                filter_mode=filter_mode,
            )
        except Exception:
            return _redirect_monitor("probe-failed", service_key=service_key, mode=mode, filter_mode=filter_mode)

    @router.get("/dashboard/admin/monitor/status")
    async def admin_monitor_status(request: Request) -> Response:
        _, error = await _auth(request, any_permissions=(PERM_VIEW_WORKBENCH,))
        if error is not None:
            return error
        monitor = _monitor_from_request(request)
        if monitor is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(monitor.get_dashboard_payload)
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    def _redirect_learned(return_query: str, result: str) -> RedirectResponse:
        tab_val = "active"
        status_val = "all"
        target_val = ""
        has_status = False
        for part in (return_query or "").split("&"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "tab" and v in {"active", "learned"}:
                tab_val = v
            elif k == "view" and v in {"by_template", "list"}:
                tab_val = "active" if v == "by_template" else "learned"
            elif k == "status" and v in {"candidate", "active", "revoked", "denylisted", "all"}:
                status_val = v
                has_status = True
            elif k == "target" and ":" in v and len(v) <= 80:
                try:
                    tk, tid = parse_target_key(v)
                    target_val = f"{tk}:{tid}"
                except ValueError:
                    pass
        if not has_status:
            status_val = "all" if tab_val == "active" else "candidate"
        params = [f"tab={tab_val}", f"status={status_val}"]
        if target_val:
            params.append(f"target={quote(target_val, safe=':')}")
        params.append(f"result={result}")
        return RedirectResponse(
            f"/dashboard/presets?{'&'.join(params)}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/learned-rules")
    async def admin_learned_rules_page(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        raw_view = (request.query_params.get("view") or "by_template").strip().lower()
        target_tab = "active" if raw_view == "by_template" else "learned"
        default_status = "all" if target_tab == "active" else "candidate"
        raw_status = (request.query_params.get("status") or default_status).strip().lower()
        status_val = (
            raw_status
            if raw_status in {"candidate", "active", "revoked", "denylisted", "all"}
            else default_status
        )
        params = [f"tab={target_tab}", f"status={status_val}"]
        raw_target = (request.query_params.get("target") or "").strip()
        if raw_target:
            try:
                tk, tid = parse_target_key(raw_target)
                params.append(f"target={quote(f'{tk}:{tid}', safe=':')}")
            except ValueError:
                pass
        raw_result = (request.query_params.get("result") or "").strip().lower()
        if raw_result in _LEARNED_RESULT_NOTICES:
            params.append(f"result={raw_result}")
        return RedirectResponse(
            f"/dashboard/presets?{'&'.join(params)}",
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/learned-rules/templates/edit")
    async def edit_learned_template_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=32768)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, target_id = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")

        body = form.get("body", "").replace("\r\n", "\n").strip()
        if not body:
            return _redirect_learned(ret_query, "invalid")
        if len(body.encode("utf-8")) > 1800:
            return _redirect_learned(ret_query, "tpl-too-long")

        responder = _responder_from_request(request)
        if target_kind in EDITABLE_BUILTIN_TEMPLATE_IDS:
            templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
            if _templates_dir_active_for_presets(request, templates_dir):
                async with templates_lock:
                    cur_tpl_cat = await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                    existing_tpl = cur_tpl_cat.get(target_kind)
                    spec = SYSTEM_TEMPLATE_MAP.get(target_kind)
                    title = (
                        existing_tpl.title
                        if existing_tpl is not None
                        else (spec.title if spec is not None else target_kind)
                    )
                    description = (
                        existing_tpl.description
                        if existing_tpl is not None
                        else (spec.description if spec is not None else "")
                    )
                    try:
                        await asyncio.to_thread(
                            write_template_file,
                            templates_dir,
                            template_id=target_kind,
                            title=title,
                            body=body,
                            slot=target_kind,
                            required=True,
                            enabled=True,
                            description=description,
                        )
                    except ValueError:
                        return _redirect_learned(ret_query, "invalid")
                    if responder is not None and hasattr(responder, "reload_templates"):
                        await asyncio.to_thread(responder.reload_templates)
            try:
                await asyncio.to_thread(
                    store.set_builtin_template_override,
                    target_kind,
                    body,
                    operator_username=principal.username,
                )
            except ValueError:
                return _redirect_learned(ret_query, "invalid")
            if responder is not None and hasattr(responder, "reload_builtin_templates"):
                await asyncio.to_thread(responder.reload_builtin_templates)
            return _redirect_learned(ret_query, "tpl-saved")

        if target_kind == "preset":
            async with preset_publish_lock:
                preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
                existing = preset_catalog.get_by_id(target_id) if preset_catalog is not None else None
                if existing is None:
                    return _redirect_learned(ret_query, "missing-preset")
                corpus_dir, _, dynamic_dir, _, _, _ = _rag_paths_from_request(request, store)
                if dynamic_dir is None:
                    return _redirect_learned(ret_query, "tpl-no-dir")
                title = form.get("title", "").strip() or existing.title
                applicability = form.get("applicability", "").strip()
                raw_aliases = form.get("aliases", "")
                aliases = [
                    line.strip()
                    for line in raw_aliases.replace("\r\n", "\n").split("\n")
                    if line.strip()
                ]
                guardrail_reasons = await asyncio.to_thread(
                    preset_pii_and_oneoff_guardrails,
                    title=title,
                    aliases=aliases,
                    applicability=applicability,
                    body=body,
                    policy_catalog=_active_policy_catalog(request, store),
                )
                if guardrail_reasons:
                    return _redirect_learned(ret_query, "tpl-guardrail")
                try:
                    snapshot = await asyncio.to_thread(
                        snapshot_dynamic_preset_files,
                        dynamic_dir,
                        existing.preset_id,
                    )
                except OSError:
                    return _redirect_learned(ret_query, "write-error")
                written_path: Path | None = None
                try:
                    written_path = await asyncio.to_thread(
                        write_dynamic_preset,
                        dynamic_dir,
                        preset_id=existing.preset_id,
                        title=title,
                        aliases=aliases,
                        applicability=applicability,
                        body=body,
                    )
                    eff_sp, eff_dp = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
                    await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_sp, eff_dp)
                    if responder is not None and hasattr(responder, "reload_presets"):
                        await asyncio.to_thread(responder.reload_presets)
                except (ValueError, OSError) as exc:
                    try:
                        await asyncio.to_thread(
                            restore_dynamic_preset_files,
                            dynamic_dir,
                            existing.preset_id,
                            snapshot,
                            written_path,
                        )
                    except OSError:
                        pass
                    return _redirect_learned(
                        ret_query,
                        "conflict" if isinstance(exc, ValueError) else "write-error",
                    )
                return _redirect_learned(ret_query, "tpl-saved")

        return _redirect_learned(ret_query, "invalid")

    @router.post("/dashboard/admin/learned-rules/templates/reset")
    async def reset_learned_template_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, _ = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")
        if target_kind not in EDITABLE_BUILTIN_TEMPLATE_IDS:
            return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        templates_dir, _, _ = _extra_asset_paths_from_request(request, store)
        if _templates_dir_active_for_presets(request, templates_dir):
            async with templates_lock:
                await asyncio.to_thread(
                    reset_system_template_to_default,
                    templates_dir,
                    target_kind,
                )
                if responder is not None and hasattr(responder, "reload_templates"):
                    await asyncio.to_thread(responder.reload_templates)
        await asyncio.to_thread(store.reset_builtin_template_override, target_kind)
        if responder is not None and hasattr(responder, "reload_builtin_templates"):
            await asyncio.to_thread(responder.reload_builtin_templates)
        return _redirect_learned(ret_query, "tpl-reset")

    def _learned_rule_write_guard_kwargs(request: Request, store: SupportStore, target_kind: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"policy_catalog": _active_policy_catalog(request, store)}
        if target_kind == "onsite":
            responder = _responder_from_request(request)
            pipeline = getattr(request.app.state, "support_pipeline", None)
            kwargs.update(
                existing_preset_aliases=build_preset_alias_owner_map(_active_preset_catalog(request)),
                gray_enroll_keyword=getattr(responder, "gray_enroll_keyword", "")
                or getattr(pipeline, "gray_enroll_keyword", ""),
                filter_rule_catalog=_active_filter_rule_catalog(request, store),
            )
        return kwargs

    @router.post("/dashboard/admin/learned-rules/create")
    async def create_learned_rule_route(request: Request) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip()
        try:
            target_kind, target_id = parse_target_key(form.get("target_key", ""))
        except ValueError:
            return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
        if target_kind == "preset" and preset_catalog is not None and preset_catalog.get_by_id(target_id) is None:
            return _redirect_learned(ret_query, "missing-preset")
        match_type = form.get("match_type", "exact").strip().lower()
        pattern = form.get("pattern", "").strip()
        try:
            await asyncio.to_thread(
                store.create_manual_learned_rule,
                target_kind=target_kind,
                target_id=target_id,
                match_type=match_type,
                pattern=pattern,
                operator_username=principal.username,
                **_learned_rule_write_guard_kwargs(request, store, target_kind),
            )
        except ValueError as exc:
            if str(exc) == "private_pattern":
                return _redirect_learned(ret_query, "private-pattern")
            if "duplicate_pattern" in str(exc):
                return _redirect_learned(ret_query, "conflict")
            return _redirect_learned(ret_query, "invalid")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "created")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/approve")
    async def approve_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=8192)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'candidate').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        raw_target_key = form.get("target_key", "").strip()
        new_target_kind: str | None = None
        new_target_id: str | None = None
        if raw_target_key:
            try:
                new_target_kind, new_target_id = parse_target_key(raw_target_key)
            except ValueError:
                return _redirect_learned(ret_query, "invalid")
        responder = _responder_from_request(request)
        preset_catalog = getattr(responder, "preset_catalog", None) if responder is not None else None
        existing = await asyncio.to_thread(store.get_learned_rule, rule_id)
        if existing is None:
            return _redirect_learned(ret_query, "not-found")
        eff_kind = new_target_kind or existing.target_kind
        eff_tid = new_target_id or existing.target_id
        if eff_kind == "preset" and preset_catalog is not None and preset_catalog.get_by_id(eff_tid) is None:
            return _redirect_learned(ret_query, "missing-preset")
        match_type = form.get("match_type", "").strip().lower() or None
        pattern = form.get("normalized_pattern", "").strip() or None
        try:
            updated = await asyncio.to_thread(
                store.approve_learned_rule,
                rule_id,
                operator_username=principal.username,
                match_type=match_type,
                normalized_pattern=pattern,
                target_kind=new_target_kind,
                target_id=new_target_id,
                **_learned_rule_write_guard_kwargs(request, store, eff_kind),
            )
        except ValueError as exc:
            if str(exc) == "private_pattern":
                return _redirect_learned(ret_query, "private-pattern")
            if "duplicate_pattern" in str(exc):
                return _redirect_learned(ret_query, "conflict")
            return _redirect_learned(ret_query, "invalid")
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "approved")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/reject")
    async def reject_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'candidate').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        updated = await asyncio.to_thread(
            store.set_learned_rule_status,
            rule_id,
            status="denylisted",
            operator_username=principal.username,
            reason="manual_reject",
        )
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        responder = _responder_from_request(request)
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "rejected")

    @router.post("/dashboard/admin/learned-rules/{rule_id}/revoke")
    async def revoke_learned_rule_route(request: Request, rule_id: int) -> Response:
        principal, error = await _auth(request, required_permission=PERM_REVIEW_PRESET)
        if error is not None or principal is None:
            return error or _plain_error(403, "review permission required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        ret_query = form.get("return_query", "").strip() or f"status={form.get('return_status', 'active').strip()}"
        if rule_id < 1 or rule_id > _MAX_SQLITE_INTEGER:
            return _redirect_learned(ret_query, "invalid")
        updated = await asyncio.to_thread(
            store.set_learned_rule_status,
            rule_id,
            status="revoked",
            operator_username=principal.username,
            reason="manual_revoke",
        )
        if updated is None:
            return _redirect_learned(ret_query, "not-found")
        responder = _responder_from_request(request)
        if responder is not None and hasattr(responder, "reload_learned_rules"):
            await asyncio.to_thread(responder.reload_learned_rules)
        return _redirect_learned(ret_query, "revoked")

    @router.get("/dashboard/admin/logs")
    async def admin_logs_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        parsed = _parse_logs_query_params(request.query_params, now_epoch=store.now())
        page_size = parsed["page_size"]

        def _query_page(page: int) -> dict[str, Any]:
            return store.query_system_logs(
                level=parsed["level"],
                component=parsed["component"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                since_epoch=parsed["since_epoch"],
                limit=page_size,
                offset=(page - 1) * page_size,
                order=parsed["order"],
            )

        page = parsed["page"]
        query_res = await asyncio.to_thread(_query_page, page)
        total = query_res["total"]
        if page > 1 and (page - 1) * page_size >= total:
            page = max(1, (total + page_size - 1) // page_size)
            if total:
                query_res = await asyncio.to_thread(_query_page, page)
        retention_seconds, debug_retention_seconds, max_rows = _log_retention_policy_from_request(
            request
        )
        notice, notice_kind = _logs_notice_from_params(request.query_params)
        main = (
            _compact_page_head(
                title="系统运行日志",
            )
            + render_admin_logs_page(
                query_res,
                level=parsed["level"],
                component=parsed["component"],
                window=parsed["window"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                order=parsed["order"],
                page=page,
                page_size=page_size,
                retention_seconds=retention_seconds,
                debug_retention_seconds=debug_retention_seconds,
                max_rows=max_rows,
                notice=notice,
                notice_kind=notice_kind,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="logs",
                main=main,
                footer="运行日志",
                script=LOGS_SCRIPT,
                extra_css=LOGS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/logs"),
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_LOGS_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/logs/feed")
    async def admin_logs_feed(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        parsed = _parse_logs_query_params(request.query_params, now_epoch=store.now())
        after_id = _parse_optional_log_int(request.query_params.get("after_id"), allow_zero=True)
        raw_limit = _parse_optional_log_int(request.query_params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else 50, 100))
        order = "asc" if after_id is not None else parsed["order"]
        query_res = await asyncio.to_thread(
            store.query_system_logs,
            level=parsed["level"],
            component=parsed["component"],
            q=parsed["q"],
            seq=parsed["seq"],
            batch_id=parsed["batch_id"],
            case_id=parsed["case_id"],
            reply_id=parsed["reply_id"],
            trace_id=parsed["trace_id"],
            since_epoch=parsed["since_epoch"],
            after_id=after_id,
            limit=limit,
            offset=0,
            order=order,
        )
        return JSONResponse(
            {
                "items": [serialize_log_item(item) for item in query_res["items"]],
                "total": int(query_res["total"]),
                "latest_log_id": int(query_res["latest_log_id"]),
                "counts_by_level": dict(query_res["counts_by_level"]),
                "counts_24h": dict(query_res["counts_24h"]),
                "has_more": bool(query_res["has_more"]),
            },
            headers=_SECURITY_HEADERS,
        )

    @router.get("/dashboard/admin/logs/export")
    async def admin_logs_export(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        fmt = (request.query_params.get("format") or "jsonl").strip().lower() or "jsonl"
        if fmt not in VALID_LOG_EXPORT_FORMATS:
            return _plain_error(400, "invalid export format")

        raw_limit = _parse_optional_log_int(request.query_params.get("limit"))
        limit = max(1, min(raw_limit if raw_limit is not None else DEFAULT_LOG_EXPORT_LIMIT, DEFAULT_LOG_EXPORT_LIMIT))

        now_epoch = store.now()
        parsed = _parse_logs_query_params(request.query_params, now_epoch=now_epoch)

        def _fetch_and_format() -> tuple[bytes, str, int, bool]:
            items, truncated = store.export_system_logs(
                level=parsed["level"],
                component=parsed["component"],
                q=parsed["q"],
                seq=parsed["seq"],
                batch_id=parsed["batch_id"],
                case_id=parsed["case_id"],
                reply_id=parsed["reply_id"],
                trace_id=parsed["trace_id"],
                since_epoch=parsed["since_epoch"],
                order=parsed["order"],
                limit=limit,
            )
            payload_text, media_type = format_logs_export(items, fmt=fmt)
            return payload_text.encode("utf-8"), media_type, len(items), truncated

        body_bytes, media_type, exported_count, truncated = await asyncio.to_thread(_fetch_and_format)
        filename = build_log_export_filename(
            fmt=fmt,
            now_epoch=now_epoch,
            level=parsed["level"],
            component=parsed["component"],
            seq=parsed["seq"],
            batch_id=parsed["batch_id"],
            case_id=parsed["case_id"],
            reply_id=parsed["reply_id"],
            trace_id=parsed["trace_id"],
        )

        # Record export audit event AFTER fetching so the download snapshot stays clean.
        log_info(
            "dashboard",
            "logs.exported",
            f"管理员导出运行日志：{exported_count} 条（{fmt.upper()}）",
            flow_stage="运行日志 → 导出日志",
            detail={
                "format": fmt,
                "count": exported_count,
                "truncated": truncated,
                "limit": limit,
                "level": parsed["level"] or "all",
                "component": parsed["component"] or "all",
                "window": parsed["window"],
                "order": parsed["order"],
                "operator": principal.username,
            },
            store=store,
        )

        headers = {
            **_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Count": str(exported_count),
            "X-Export-Truncated": "true" if truncated else "false",
            "X-Export-Limit": str(limit),
        }
        return Response(content=body_bytes, media_type=media_type, headers=headers)

    @router.post("/dashboard/admin/logs/purge")
    async def admin_logs_purge(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        action = form.get("action", "").strip().lower()
        if action not in {"expired", "debug"}:
            return _redirect_logs("invalid-action")
        try:
            if action == "expired":
                retention_seconds, debug_retention_seconds, max_rows = (
                    _log_retention_policy_from_request(request)
                )
                deleted = await asyncio.to_thread(
                    store.purge_expired_system_logs,
                    retention_seconds=retention_seconds,
                    debug_retention_seconds=debug_retention_seconds,
                    max_rows=max_rows,
                )
                log_info(
                    "dashboard",
                    "logs.purged",
                    f"管理员清理过期运行日志：删除 {deleted} 条",
                    flow_stage="运行日志 → 清理过期日志",
                    detail={
                        "action": "expired",
                        "deleted": deleted,
                        "retention_seconds": retention_seconds,
                        "debug_retention_seconds": debug_retention_seconds,
                        "max_rows": max_rows,
                        "operator": principal.username,
                    },
                    store=store,
                )
                return _redirect_logs("purged-expired", deleted=deleted)
            deleted = await asyncio.to_thread(store.clear_system_logs, level="debug")
            log_info(
                "dashboard",
                "logs.purged",
                f"管理员清空 DEBUG 运行日志：删除 {deleted} 条",
                flow_stage="运行日志 → 清空 DEBUG 日志",
                detail={"action": "debug", "deleted": deleted, "operator": principal.username},
                store=store,
            )
            return _redirect_logs("purged-debug", deleted=deleted)
        except Exception:
            return _redirect_logs("purge-failed")

    @router.get("/dashboard/announcements")
    async def announcements_board_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not principal.is_admin:
            home = _default_home_for_principal(principal)
            sep = "&" if "?" in home else "?"
            return RedirectResponse(
                f"{home}{sep}announcements=open",
                status_code=303,
                headers=_SECURITY_HEADERS,
            )
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, requested_page = _announcement_filters(request.query_params)

        def load_page():
            page_size = 200
            counts = store.count_announcements()
            count = counts["pinned" if active_filter == "pinned" else "total"]
            page_count = max(1, (count + page_size - 1) // page_size)
            page = min(requested_page, page_count)
            announcements = store.list_announcements(
                pinned_only=active_filter == "pinned",
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            return announcements, counts, page, page_count

        announcements, counts, page, page_count = await asyncio.to_thread(load_page)
        result = request.query_params.get("result", "").strip().lower()
        raw_edit_id = request.query_params.get("edit", "")
        edit_id = int(raw_edit_id) if raw_edit_id.isascii() and raw_edit_id.isdigit() and len(raw_edit_id) <= 19 else 0
        notice, notice_kind = ANNOUNCEMENT_RESULT_NOTICES.get(
            result,
            ("", "info"),
        )
        main = (
            _compact_page_head(title="公告板")
            + render_announcements_page(
                announcements,
                counts=counts,
                is_admin=True,
                active_filter=active_filter,
                page=page,
                page_count=page_count,
                notice=notice,
                notice_kind=notice_kind,
                edit_id=edit_id if result == "invalid" else 0,
                open_composer=result == "invalid" and request.query_params.get("compose") == "1",
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="announcements",
                main=main,
                footer="公告板",
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/announcements"),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    @router.get("/dashboard/announcements/status")
    async def announcements_status(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        payload = await asyncio.to_thread(
            store.get_announcement_status_summary,
            principal.username,
        )
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    announcement_page_size = 100

    @router.get("/dashboard/announcements/feed")
    async def announcements_feed(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        raw_cursor = request.query_params.get("cursor")
        raw_focus = request.query_params.get("focus_id")
        cursor = None
        focus_id = None
        try:
            if raw_cursor is not None:
                if len(raw_cursor) > 160 or raw_focus is not None:
                    raise ValueError
                revision, snapshot, direction, pin, pin_time, published, aid = raw_cursor.split(":")
                cursor = (int(revision), int(snapshot), direction, int(pin), float(pin_time), float(published), int(aid))
                if (
                    not 0 <= cursor[0] <= _MAX_SQLITE_INTEGER
                    or not 0 <= cursor[1] <= _MAX_SQLITE_INTEGER
                    or direction not in {"prev", "next"}
                    or cursor[3] not in {0, 1}
                    or not math.isfinite(cursor[4]) or not math.isfinite(cursor[5])
                    or not 1 <= cursor[6] <= _MAX_SQLITE_INTEGER
                ):
                    raise ValueError
            elif raw_focus is not None:
                focus_id = int(raw_focus)
                if not 1 <= focus_id <= _MAX_SQLITE_INTEGER:
                    raise ValueError
        except ValueError:
            return _plain_error(400, "invalid announcement page")
        try:
            payload = await asyncio.to_thread(
                store.list_announcements_for_user,
                principal.username,
                limit=announcement_page_size,
                cursor=cursor,
                focus_id=focus_id,
            )
        except ValueError:
            return _plain_error(409, "announcement order changed")
        return JSONResponse(payload, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/announcements/read")
    async def announcements_mark_read(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=1)
        if not form:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        try:
            if "publish_seqs" in form:
                versions = form["publish_seqs"].split(",")
                if len(versions) > announcement_page_size or not all(
                    version.isascii() and version.isdecimal() and len(version) <= 19 for version in versions
                ):
                    raise ValueError
                publish_seqs = [int(version) for version in versions]
                if not all(1 <= seq <= _MAX_SQLITE_INTEGER for seq in publish_seqs):
                    raise ValueError
                status = await asyncio.to_thread(
                    store.mark_displayed_announcements_read, principal.username, publish_seqs,
                )
            elif "up_to_seq" in form:
                up_to_seq = int(form["up_to_seq"])
                if not 0 <= up_to_seq <= _MAX_SQLITE_INTEGER:
                    raise ValueError
                # Old clients can use a prefix only when that many versions could all fit on a page.
                await asyncio.to_thread(
                    store.mark_announcements_read, principal.username,
                    up_to_seq=up_to_seq, max_prefix=announcement_page_size,
                )
                status = await asyncio.to_thread(store.get_announcement_status_summary, principal.username)
            else:
                raise ValueError
        except ValueError:
            return _plain_error(400, "invalid announcement read receipt")
        return JSONResponse({"ok": True, **status}, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/admin/announcements/create")
    async def admin_create_announcement(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        title = form.get("title", "")
        content = form.get("content", "")
        is_pinned = form.get("is_pinned", "").strip().lower() in {"1", "true", "on", "yes"}
        try:
            created = await asyncio.to_thread(
                store.create_announcement,
                title=title,
                content=content,
                is_pinned=is_pinned,
                author_username=principal.username,
                author_display_name=principal.display_name,
            )
        except ValueError:
            return _redirect_announcements("invalid", compose=True)
        log_info(
            "dashboard",
            "announcement.created",
            f"管理员发布公告 #{created['announcement_id']}：{created['title']}",
            flow_stage="公告板 → 发布公告",
            detail={
                "announcement_id": created["announcement_id"],
                "is_pinned": created["is_pinned"],
                "publish_seq": created["publish_seq"],
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_announcements("created", anchor_id=int(created["announcement_id"]))

    @router.post("/dashboard/admin/announcements/{announcement_id}/edit")
    async def admin_edit_announcement(request: Request, announcement_id: int) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        submit_action = form.get("submit_action", "resend").strip().lower()
        if submit_action not in {"resend", "save"}:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page, edit_id=announcement_id)
        resend = submit_action != "save"
        is_pinned = form.get("is_pinned", "").strip().lower() in {"1", "true", "on", "yes"}
        try:
            updated = await asyncio.to_thread(
                store.update_announcement,
                announcement_id,
                title=form.get("title", ""),
                content=form.get("content", ""),
                is_pinned=is_pinned,
                operator_username=principal.username,
                operator_display_name=principal.display_name,
                resend=resend,
            )
        except ValueError:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page, edit_id=announcement_id)
        if updated is None:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.resent" if resend else "announcement.updated",
            (
                f"管理员编辑并重新发送公告 #{announcement_id}（第 {updated['send_count']} 次发送）：{updated['title']}"
                if resend
                else f"管理员保存公告修改 #{announcement_id}：{updated['title']}"
            ),
            flow_stage="公告板 → 编辑并重新发送" if resend else "公告板 → 保存公告修改",
            detail={
                "announcement_id": announcement_id,
                "resend": resend,
                "is_pinned": updated["is_pinned"],
                "publish_seq": updated["publish_seq"],
                "send_count": updated["send_count"],
                "operator": principal.username,
            },
            store=store,
        )
        dest_filter = active_filter if (updated["is_pinned"] or active_filter != "pinned") else "all"
        return _redirect_announcements(
            "resent" if resend else "saved",
            active_filter=dest_filter,
            page=page if dest_filter == active_filter else 1,
            anchor_id=announcement_id,
        )

    @router.post("/dashboard/admin/announcements/{announcement_id}/pin")
    async def admin_pin_announcement(request: Request, announcement_id: int) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        raw_pin = form.get("is_pinned", "").strip().lower()
        if raw_pin not in {"1", "0", "true", "false"}:
            return _redirect_announcements("invalid", active_filter=active_filter, page=page)
        is_pinned = raw_pin in {"1", "true"}
        updated = await asyncio.to_thread(
            store.set_announcement_pinned,
            announcement_id,
            is_pinned=is_pinned,
            operator_username=principal.username,
            operator_display_name=principal.display_name,
        )
        if updated is None:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.pinned" if is_pinned else "announcement.unpinned",
            f"管理员{'置顶' if is_pinned else '取消置顶'}公告 #{announcement_id}：{updated['title']}",
            flow_stage="公告板 → 置顶管理",
            detail={
                "announcement_id": announcement_id,
                "is_pinned": is_pinned,
                "operator": principal.username,
            },
            store=store,
        )
        anchor_id = announcement_id if (is_pinned or active_filter != "pinned") else None
        return _redirect_announcements(
            "pinned" if is_pinned else "unpinned",
            active_filter=active_filter,
            page=page,
            anchor_id=anchor_id,
        )

    @router.post("/dashboard/admin/announcements/{announcement_id}/delete")
    async def admin_delete_announcement(request: Request, announcement_id: int) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_filter, page = _announcement_filters(form)
        if announcement_id < 1 or announcement_id > _MAX_SQLITE_INTEGER:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_announcements("invalid", active_filter=active_filter, page=page)
        deleted = await asyncio.to_thread(store.delete_announcement, announcement_id)
        if not deleted:
            return _redirect_announcements("not-found", active_filter=active_filter, page=page)
        log_info(
            "dashboard",
            "announcement.deleted",
            f"管理员删除公告 #{announcement_id}",
            flow_stage="公告板 → 删除公告",
            detail={
                "announcement_id": announcement_id,
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_announcements("deleted", active_filter=active_filter, page=page)

    @router.get("/dashboard/staff-feedback")
    async def staff_feedback_page(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        active_status, active_category, page = _staff_feedback_filters(request.query_params)
        try:
            focus_id = int(request.query_params.get("focus", ""))
        except ValueError:
            focus_id = 0
        items, counts, page, page_count = await asyncio.to_thread(
            store.load_staff_feedback_page,
            status=active_status,
            category=active_category,
            submitter_username=None if principal.is_admin else principal.username,
            page=page,
            focus_id=focus_id if 1 <= focus_id <= _MAX_SQLITE_INTEGER else None,
        )
        unread_revisions = {
            row["feedback_id"]: store.staff_feedback_reply_revision(row)
            for row in items if row["submitter_unread_reply"]
        } if not principal.is_admin else {}
        read_snapshot = ""
        if unread_revisions:
            snapshot = base64.urlsafe_b64encode(
                json.dumps(unread_revisions, separators=(",", ":")).encode(),
            ).decode("ascii")
            tag = _staff_feedback_read_tag(
                staff_feedback_read_key, principal.username, (active_status, active_category, page), snapshot,
            )
            read_snapshot = f"{snapshot}.{tag}"
        notice, notice_kind = STAFF_FEEDBACK_RESULT_NOTICES.get(
            request.query_params.get("result", "").strip().lower(),
            ("", "info"),
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        open_counts = (
            _open_case_counts(store, principal)
            if principal.has_permission(PERM_VIEW_WORKBENCH)
            else None
        )
        page_title = "馆员反馈" if principal.is_admin else "问题反馈"
        page_subtitle = (
            "" if principal.is_admin
            else "向管理员反馈 BUG（支持录屏演示流程）、申请工作权限或提出改进建议"
        )
        main = (
            _compact_page_head(title=page_title, subtitle=page_subtitle)
            + render_staff_feedback_page(
                items,
                counts=counts,
                is_admin=principal.is_admin,
                current_username=principal.username,
                active_status=active_status,
                active_category=active_category,
                page=page,
                page_count=page_count,
                notice=notice,
                notice_kind=notice_kind,
                unread_reply_ids=frozenset(unread_revisions),
                read_snapshot=read_snapshot,
            )
        )
        badge_cnt = counts["open" if principal.is_admin else "unread_reply"]
        resp = _response(
            _page_frame(
                principal=principal,
                active="staff_feedback",
                main=main,
                footer=page_title,
                script=STAFF_FEEDBACK_SCRIPT,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(
                    request, default="/dashboard/staff-feedback"
                ),
                open_case_counts=open_counts,
                staff_feedback_badge_count=badge_cnt,
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_STAFF_FEEDBACK_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/staff-feedback/mark-read")
    async def staff_feedback_mark_read(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if principal.is_admin:
            return _plain_error(403, "librarian access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=16 * 1024, max_fields=4)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        filters = _staff_feedback_filters(form, prefix="filter_")
        status, category, page = filters
        snapshot, separator, tag = form.get("read_snapshot", "").partition(".")
        if not snapshot or not separator:
            return _plain_error(400, "invalid feedback snapshot")
        expected = _staff_feedback_read_tag(staff_feedback_read_key, principal.username, filters, snapshot)
        if not hmac.compare_digest(expected.encode(), tag.encode()):
            return _redirect_staff_feedback("mark-read-stale", status=status, category=category, page=page)

        revisions = {
            int(fid): version for fid, version in json.loads(base64.urlsafe_b64decode(snapshot)).items()
        }
        await asyncio.to_thread(store.mark_staff_feedback_replies_seen, principal.username, revisions)
        return _redirect_staff_feedback("", status=status, category=category, page=page)

    @router.post("/dashboard/staff-feedback/submit")
    async def staff_feedback_submit(request: Request) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")

        wants_json = "application/json" in (request.headers.get("accept") or "").lower()

        def _submit_error(code: str, http_status: int) -> Response:
            msg, _ = STAFF_FEEDBACK_RESULT_NOTICES.get(code, ("提交失败，请稍后重试。", "error"))
            if wants_json:
                return JSONResponse(
                    {"ok": False, "result": code, "message": msg},
                    status_code=http_status,
                    headers=_SECURITY_HEADERS,
                )
            return _redirect_staff_feedback(code)

        if staff_feedback_rate_limiter.is_limited(client_ip="", username=principal.username):
            return _submit_error("rate-limited", 429)

        content_type = (request.headers.get("content-type") or "").strip().lower()
        uploads: list[tuple[str, bytes]] = []
        if content_type.startswith("multipart/form-data"):
            fields, raw_uploads, parse_status = await _read_multipart_uploads(
                request,
                max_bytes=_MAX_STAFF_FEEDBACK_MULTIPART_BYTES,
                file_field="attachments",
            )
            if parse_status == 413:
                return _submit_error("too-large", 413)
            if parse_status != 200:
                return _plain_error(400, "invalid multipart form")
            for idx, (fname, payload_bytes) in enumerate(raw_uploads, start=1):
                clean_fname = (fname or "").strip()
                if not payload_bytes:
                    if clean_fname:
                        return _submit_error("unsupported-file", 400)
                    continue
                uploads.append((clean_fname or f"attachment-{idx}", payload_bytes))
        else:
            form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=16)
            if form is None:
                return _plain_error(400, "invalid form")
            fields = form

        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        category = fields.get("category", "other").strip().lower()
        title = fields.get("title", "")
        content = fields.get("content", "")
        page_context = fields.get("page_context", "")

        title_clean = " ".join(title.split()).strip()
        content_clean = content.strip()
        if (
            category not in VALID_STAFF_FEEDBACK_CATEGORIES
            or not title_clean
            or len(title_clean) > 120
            or not content_clean
            or len(content_clean) > 4000
        ):
            return _submit_error("invalid", 400)

        if len(uploads) > STAFF_FEEDBACK_MAX_ATTACHMENTS:
            return _submit_error("too-many-files", 400)
        if sum(len(data) for _, data in uploads) > STAFF_FEEDBACK_MAX_TOTAL_BYTES:
            return _submit_error("too-large", 400)

        fb_media_store = getattr(store, "staff_feedback_media_store", None)
        if uploads and fb_media_store is None:
            return _submit_error("storage-unavailable", 503)

        def _persist_submission() -> dict[str, Any]:
            with store._lock:
                saved_records: list[dict[str, Any]] = []
                saved_storage_names: list[str] = []
                video_count = 0
                try:
                    for orig_name, data in uploads:
                        assert fb_media_store is not None
                        stored = fb_media_store.save_bytes(data, original_filename=orig_name, pending=True)
                        saved_storage_names.append(stored.storage_name)
                        if stored.kind == "video":
                            video_count += 1
                            if video_count > STAFF_FEEDBACK_MAX_VIDEOS:
                                raise MediaValidationError("too_many_videos")
                        saved_records.append(
                            {
                                "kind": stored.kind,
                                "original_filename": stored.original_filename,
                                "mime_type": stored.mime_type,
                                "byte_size": stored.byte_size,
                                "storage_name": stored.storage_name,
                                "sha256": stored.sha256,
                            }
                        )
                    feedback = store.create_staff_feedback(
                        category=category,
                        title=title,
                        content=content,
                        page_context=page_context,
                        submitter_username=principal.username,
                        submitter_display_name=principal.display_name,
                        attachments=saved_records,
                    )
                except Exception:
                    if fb_media_store is not None and saved_storage_names:
                        finish_pending_uploads(fb_media_store.root_dir, saved_storage_names, committed=False)
                    raise
                if fb_media_store is not None and saved_storage_names:
                    finish_pending_uploads(fb_media_store.root_dir, saved_storage_names, committed=True)
                return feedback

        try:
            created = await asyncio.to_thread(_persist_submission)
        except MediaValidationError as exc:
            err_code = str(exc)
            if err_code == "attachment_too_large":
                return _submit_error("too-large", 413)
            if err_code == "too_many_videos":
                return _submit_error("too-many-files", 400)
            if err_code == "media_dir_symlink_not_allowed":
                return _submit_error("storage-unavailable", 503)
            return _submit_error("unsupported-file", 400)
        except ValueError:
            return _submit_error("invalid", 400)

        staff_feedback_rate_limiter.record_failure(client_ip="", username=principal.username)
        fid = int(created["feedback_id"])
        att_cnt = len(created.get("attachments") or ())
        log_info(
            "dashboard",
            "staff_feedback.created",
            f"{principal.username} 提交馆员反馈 #{fid}（{category}，附件 {att_cnt} 个）：{created['title']}",
            flow_stage="馆员反馈 → 提交反馈",
            detail={
                "feedback_id": fid,
                "category": category,
                "attachment_count": att_cnt,
                "submitter": principal.username,
            },
            store=store,
        )
        redir_url = _staff_feedback_redirect_url("created", anchor_id=fid)
        if wants_json:
            ok_msg, _ = STAFF_FEEDBACK_RESULT_NOTICES["created"]
            return JSONResponse(
                {
                    "ok": True,
                    "feedback_id": fid,
                    "message": ok_msg,
                    "redirect_url": redir_url,
                },
                headers=_SECURITY_HEADERS,
            )
        return RedirectResponse(redir_url, status_code=303, headers=_SECURITY_HEADERS)

    @router.get("/dashboard/staff-feedback/attachments/{attachment_id}")
    async def serve_staff_feedback_attachment(
        request: Request, attachment_id: int
    ) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if attachment_id < 1 or attachment_id > _MAX_SQLITE_INTEGER:
            return _plain_error(404, "not found")
        att = await asyncio.to_thread(store.get_staff_feedback_attachment, attachment_id)
        if att is None:
            return _plain_error(404, "not found")
        if not principal.is_admin and str(att.get("submitter_username") or "") != principal.username:
            return _plain_error(404, "not found")
        storage_name = str(att.get("storage_name") or "").strip()
        if not is_safe_staff_feedback_storage_name(storage_name):
            return _plain_error(404, "not found")
        fb_media_store = getattr(store, "staff_feedback_media_store", None)
        if fb_media_store is None or not hasattr(fb_media_store, "resolve_safe_path"):
            return _plain_error(404, "not found")
        file_path = await asyncio.to_thread(
            fb_media_store.resolve_safe_path, storage_name, feedback_id=att["feedback_id"]
        )
        if file_path is None:
            return _plain_error(404, "not found")

        kind = str(att.get("kind") or "file").strip().lower()
        stored_mime = str(att.get("mime_type") or "").strip().lower()
        head = await asyncio.to_thread(StaffFeedbackMediaStore.sniff_header, file_path, 128)
        if not head:
            return _plain_error(404, "not found")
        verified_mime = stored_mime
        if kind == "image":
            det = detect_image_mime(head)
            if det is None or det[0] != stored_mime:
                return _plain_error(404, "not found")
            verified_mime = det[0]
        elif kind == "video":
            det = detect_video_mime(head)
            if det is None or det[0] != stored_mime:
                return _plain_error(404, "not found")
            verified_mime = det[0]
        elif kind == "file":
            if stored_mime not in {
                "application/pdf",
                "text/plain",
                "text/csv",
                "application/json",
            }:
                return _plain_error(404, "not found")
            if stored_mime == "application/pdf" and not head.startswith(b"%PDF-"):
                return _plain_error(404, "not found")

        force_dl = request.query_params.get("download", "").strip() == "1"
        disposition = "attachment" if (kind == "file" or force_dl) else "inline"
        fallback_ext = Path(storage_name).suffix
        disp_header = _safe_content_disposition(
            disposition,
            str(att.get("original_filename") or ""),
            fallback_ext,
        )
        return FileResponse(
            path=str(file_path),
            media_type=verified_mime,
            headers={
                **_SECURITY_HEADERS,
                "Cache-Control": "no-store",
                "Content-Disposition": disp_header,
            },
        )

    @router.post("/dashboard/staff-feedback/{feedback_id}/delete")
    async def delete_or_withdraw_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
        principal, error = await _auth(request)
        if error is not None or principal is None:
            return error or _plain_error(401, "authentication required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )

        try:
            deleted, _ = await asyncio.to_thread(
                store.delete_staff_feedback,
                feedback_id,
                only_if_submitter=(None if principal.is_admin else principal.username),
                only_if_open=(not principal.is_admin),
            )
        except (OSError, sqlite3.Error):
            return _redirect_staff_feedback(
                "storage-unavailable", status=filter_status, category=filter_cat, page=filter_page,
            )
        if not deleted:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.deleted" if principal.is_admin else "staff_feedback.withdrawn",
            f"{'管理员删除' if principal.is_admin else '馆员撤回'}反馈 #{feedback_id}",
            flow_stage="馆员反馈 → 删除反馈" if principal.is_admin else "馆员反馈 → 撤回反馈",
            detail={"feedback_id": feedback_id, "operator": principal.username},
            store=store,
        )
        return _redirect_staff_feedback(
            "deleted" if principal.is_admin else "withdrawn",
            status=filter_status,
            category=filter_cat,
            page=filter_page,
        )

    @router.post("/dashboard/admin/staff-feedback/{feedback_id}/update")
    async def admin_update_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=12)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        new_status = form.get("status", "").strip().lower()
        if new_status not in VALID_STAFF_FEEDBACK_STATUSES:
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        try:
            updated = await asyncio.to_thread(
                store.update_staff_feedback_admin,
                feedback_id,
                status=new_status,
                admin_reply=form.get("admin_reply", ""),
                operator_username=principal.username,
                operator_display_name=principal.display_name,
            )
        except ValueError:
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        if updated is None:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.updated",
            f"管理员更新馆员反馈 #{feedback_id} 状态为 {new_status}",
            flow_stage="馆员反馈 → 处理与回复",
            detail={
                "feedback_id": feedback_id,
                "status": new_status,
                "has_reply": bool(updated.get("admin_reply")),
                "operator": principal.username,
            },
            store=store,
        )
        dest_status = (
            filter_status if (filter_status == "all" or filter_status == new_status) else "all"
        )
        return _redirect_staff_feedback(
            "updated",
            status=dest_status,
            category=filter_cat,
            anchor_id=feedback_id,
        )

    @router.post("/dashboard/admin/staff-feedback/{feedback_id}/delete")
    async def admin_delete_staff_feedback(
        request: Request, feedback_id: int
    ) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        filter_status, filter_cat, filter_page = _staff_feedback_filters(form, prefix="filter_")
        if feedback_id < 1 or feedback_id > _MAX_SQLITE_INTEGER:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        if form.get("confirm", "").strip().lower() != "yes":
            return _redirect_staff_feedback(
                "invalid", status=filter_status, category=filter_cat, page=filter_page,
            )
        try:
            deleted, _ = await asyncio.to_thread(store.delete_staff_feedback, feedback_id)
        except (OSError, sqlite3.Error):
            return _redirect_staff_feedback(
                "storage-unavailable", status=filter_status, category=filter_cat, page=filter_page,
            )
        if not deleted:
            return _redirect_staff_feedback(
                "not-found", status=filter_status, category=filter_cat, page=filter_page,
            )
        log_info(
            "dashboard",
            "staff_feedback.deleted",
            f"管理员删除馆员反馈 #{feedback_id}",
            flow_stage="馆员反馈 → 删除反馈",
            detail={"feedback_id": feedback_id, "operator": principal.username},
            store=store,
        )
        return _redirect_staff_feedback(
            "deleted", status=filter_status, category=filter_cat, page=filter_page,
        )

    @router.get("/dashboard/admin/users")
    async def admin_users_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        result = request.query_params.get("result", "").strip().lower()
        notice, notice_kind = _USER_RESULT_NOTICES.get(result, ("", "info"))
        imported = re.fullmatch(r"imported-([0-9]{1,4})-([0-9]{1,4})", result)
        if imported:
            notice = f"新增 {int(imported[1])} 人，跳过已有邮箱 {int(imported[2])} 人。已有账号保持不变。"
        return _users_page(request, store, principal, notice=notice, notice_kind=notice_kind)

    def _users_page(
        request: Request, store: SupportStore, principal: DashboardPrincipal, *,
        notice: str = "", notice_kind: str = "info", roster_error: str = "", roster_text: str = "",
    ) -> Response:
        main = (
            _compact_page_head(title="账号与权限")
            + render_admin_users_page(
                store.list_dashboard_users(),
                current_username=principal.username,
                sso_enabled=sso_enabled,
                roster_error=roster_error,
                roster_text=roster_text,
                notice=notice,
                notice_kind=notice_kind,
            )
        )
        return _response(
            _page_frame(
                principal=principal,
                active="users",
                main=main,
                footer="账号权限管理",
                script=_ADMIN_USERS_SCRIPT,
                theme=_theme_from_request(request),
                current_path="/dashboard/admin/users",
                open_case_counts=_open_case_counts(store),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                site_branding=_site_branding_from_request(request, store),
            ),
            status_code=400 if roster_error else 200,
            headers=_USERS_SECURITY_HEADERS,
        )

    @router.post("/dashboard/admin/users/import")
    async def admin_import_staff(request: Request) -> Response:
        if not sso_enabled:
            return _plain_error(404, "not found")
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        form = await _read_form(request, max_bytes=128 * 1024, max_fields=1)
        if form is None or "roster" not in form:
            return _users_page(request, store, principal, roster_error="名单过大或格式有误，请分批粘贴三列数据。")
        try:
            staff = parse_staff_roster(form["roster"])
        except StaffRosterError as exc:
            return _users_page(request, store, principal, roster_error=str(exc), roster_text=form["roster"])
        added, skipped = await asyncio.to_thread(store.import_dashboard_staff, staff)
        log_info(
            "dashboard", "user.roster_imported", "管理员导入馆员名单", flow_stage="账号权限 → 导入馆员名单",
            detail={"operator": principal.username, "added": added, "skipped": skipped}, store=store,
        )
        return _redirect_users(f"imported-{added}-{skipped}")

    @router.post("/dashboard/admin/users/create")
    async def admin_create_user(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=8192, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        username = (form.get("username") or [""])[0].strip()
        display_name = (form.get("display_name") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        role = (form.get("role") or ["librarian"])[0].strip().lower()
        department = (form.get("department") or [""])[0].strip()
        perms = normalize_permissions(form.get("perm") or ())
        if not valid_username(username) or not valid_password(password) or role not in ("admin", "librarian") or (department and department not in DEPARTMENT_LABELS):
            return _redirect_users("invalid")
        if username.lower() in RESERVED_BOOTSTRAP_USERNAMES:
            return _redirect_users("reserved")
        if store.get_dashboard_user(username) is not None:
            return _redirect_users("duplicate")
        try:
            created = await asyncio.to_thread(
                store.create_dashboard_user,
                username=username,
                password=password,
                display_name=display_name,
                role=role,
                permissions=ALL_LIBRARIAN_PERMISSIONS if role == "admin" else perms,
                department=department,
                is_active=True,
                sso_username=(form.get("sso_username") or [None])[0] if sso_enabled else None,
            )
        except SSOUsernameError:
            return _redirect_users("sso-invalid")
        except ValueError:
            return _redirect_users("duplicate")
        log_info(
            "dashboard", "user.created", "管理员创建账号",
            flow_stage="账号权限 → 创建账号",
            detail={
                "username": created["username"],
                "operator": principal.username,
                "role": created["role"],
                "permissions": created["permissions"],
                "department": created["department"],
                **({"sso_bound": True} if created["sso_username"] else {}),
            },
            store=store,
        )
        return _redirect_users("created")

    @router.post("/dashboard/admin/users/{username}/update")
    async def admin_update_user(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=8192, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if not valid_username(username):
            return _redirect_users("invalid")

        role = (form.get("role") or ["librarian"])[0].strip().lower()
        is_active = (form.get("is_active") or ["1"])[0].strip() == "1"
        perms = normalize_permissions(form.get("perm") or ())
        if role not in ("admin", "librarian"):
            return _redirect_users("invalid")
        if username == principal.username and (not is_active or role != "admin"):
            return _redirect_users("self-protected")
        existing_user = store.get_dashboard_user(username)
        if existing_user is None:
            return _redirect_users("not-found")
        display_name = (form.get("display_name") or [existing_user["display_name"]])[0].strip()
        if existing_user["sso_email"] and (not display_name or len(display_name) > 64):
            return _redirect_users("invalid-name")
        department = (form.get("department") or [str(existing_user.get("department") or "")])[0].strip()
        if department and department not in DEPARTMENT_LABELS:
            return _redirect_users("invalid")
        try:
            updated = store.update_dashboard_user(
                username,
                display_name=display_name,
                role=role,
                permissions=ALL_LIBRARIAN_PERMISSIONS if role == "admin" else perms,
                department=department,
                is_active=is_active,
                sso_username=(form.get("sso_username") or [None])[0] if sso_enabled else None,
                has_bootstrap_admin=bool(settings.admin_password),
            )
        except SSOUsernameError:
            return _redirect_users("sso-invalid")
        except LastActiveAdminError:
            return _redirect_users("last-admin")
        if updated is None:
            return _redirect_users("not-found")
        log_info(
            "dashboard", "user.updated", "管理员更新账号权限",
            flow_stage="账号权限 → 更新账号权限",
            detail={
                "username": updated["username"],
                "operator": principal.username,
                "role": updated["role"],
                "permissions": updated["permissions"],
                "department": updated["department"],
                "is_active": updated["is_active"],
                **({"sso_bound": bool(updated["sso_username"])}
                   if updated["sso_username"] != existing_user["sso_username"] else {}),
            },
            store=store,
        )
        return _redirect_users("updated")

    @router.post("/dashboard/admin/users/{username}/delete")
    async def admin_delete_user(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=4096, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if not valid_username(username) or form.get("confirm", "").strip().lower() != "yes":
            return _redirect_users("invalid")
        if username.lower() in RESERVED_BOOTSTRAP_USERNAMES:
            return _redirect_users("reserved")
        result = store.delete_dashboard_user(
            username, operator=principal.username, has_bootstrap_admin=bool(settings.admin_password)
        )
        if result == "deleted":
            log_info(
                "dashboard", "user.deleted", "管理员删除账号",
                flow_stage="账号权限 → 删除账号",
                detail={"username": username, "operator": principal.username}, store=store,
            )
        return _redirect_users(result)

    @router.post("/dashboard/admin/users/{username}/password")
    async def admin_reset_user_password(request: Request, username: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        new_password = form.get("new_password", "")
        if not valid_username(username) or not valid_password(new_password):
            return _redirect_users("invalid")
        try:
            ok = await asyncio.to_thread(store.set_dashboard_user_password, username, new_password)
        except ValueError:
            return _redirect_users("invalid")
        if ok:
            log_info(
                "dashboard", "user.password_reset", "管理员重置账号密码",
                flow_stage="账号权限 → 重置密码",
                detail={"username": username, "operator": principal.username}, store=store,
            )
        return _redirect_users("pw-updated" if ok else "not-found")

    @router.get("/dashboard/presets")
    async def presets_review_page(request: Request) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_REVIEW_PRESET, PERM_DRAFT_PRESET),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        can_review = principal.has_permission(PERM_REVIEW_PRESET)
        default_tab = "active" if can_review or (not principal.is_admin and principal.department != "circulation") else "draft"
        tab = request.query_params.get("tab", default_tab).strip().lower()
        valid_tabs = _VALID_PRESET_TABS | ({"learned"} if can_review else set())
        if tab not in valid_tabs:
            tab = default_tab
        can_view_drafts = principal.is_admin or principal.department == "circulation"
        if not can_view_drafts and tab in ("draft", "published", "rejected", "learned"):
            return _plain_error(403, "permission denied")
        drafts = (
            store.list_preset_drafts(status=tab, limit=100)
            if tab in ("draft", "published", "rejected")
            else []
        )
        raw_status_counts = store.count_preset_drafts_by_status() if can_view_drafts else {}
        status_counts = {
            s: max(0, int(raw_status_counts.get(s, 0)))
            for s in ("draft", "published", "rejected")
        }
        catalog = _active_preset_catalog(request)
        result_key = request.query_params.get("result", "").strip().lower()
        if tab in ("active", "learned") and result_key in _LEARNED_RESULT_NOTICES:
            notice, notice_kind = _LEARNED_RESULT_NOTICES[result_key]
        else:
            notice, notice_kind = _PRESET_RESULT_NOTICES.get(result_key, ("", "info"))
        notice_title = ""
        notice_details: list[str] = []
        if result_key == "published":
            notice_title = "AI 终审通过并已发布"
        elif result_key == "ai-rejected":
            notice_title = "AI 终审未通过"
            req_did = _parse_optional_log_int(request.query_params.get("draft_id"))
            target_draft: Mapping[str, Any] | None = None
            if req_did is not None:
                for d_item in drafts:
                    if int(d_item.get("draft_id") or 0) == req_did:
                        target_draft = d_item
                        break
            if target_draft is None:
                rejected_drafts = [
                    d_item
                    for d_item in drafts
                    if str(d_item.get("ai_review_status") or "").strip().lower() in ("rejected", "failed")
                ]
                if len(rejected_drafts) == 1:
                    target_draft = rejected_drafts[0]
            if target_draft is not None:
                raw_reasons = target_draft.get("ai_review_reasons")
                if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
                    for reason in raw_reasons:
                        clean_r = str(reason or "").strip()
                        if clean_r:
                            notice_details.append(clean_r)
                clean_sug = str(target_draft.get("ai_review_suggestion") or "").strip()
                if clean_sug:
                    notice_details.append(f"修改建议：{clean_sug}")

        learned_candidate_count: int | None = None
        templates_total_count: int | None = None
        active_override_html = ""
        learned_html = ""
        extra_css = ""
        if can_review and can_view_drafts:
            extra_css = _LEARNED_EXTRA_CSS
            summary = await asyncio.to_thread(store.learned_rules_summary)
            learned_candidate_count = int(summary.get("candidate", 0))
            builtin_overrides = dict(await asyncio.to_thread(store.get_builtin_template_overrides))
            templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
            responder = _responder_from_request(request)
            get_tpl_cat_fn = getattr(responder, "get_template_catalog", None) if responder is not None else None
            tpl_cat = None
            if callable(get_tpl_cat_fn) or _templates_dir_active_for_presets(request, templates_dir):
                tpl_cat = (
                    await asyncio.to_thread(get_tpl_cat_fn)
                    if callable(get_tpl_cat_fn)
                    else await asyncio.to_thread(TemplateCatalog.from_dir, templates_dir)
                )
                if tpl_cat is not None:
                    for tid in EDITABLE_BUILTIN_TEMPLATE_IDS:
                        tdoc = tpl_cat.get(tid)
                        if tdoc is None:
                            continue
                        if tdoc.is_modified_from_default:
                            builtin_overrides[tid] = tdoc.body
                        elif templates_dir.is_dir():
                            builtin_overrides.pop(tid, None)
            get_filter_cat_fn = getattr(responder, "get_filter_rule_catalog", None) if responder is not None else None
            filter_cat = None
            if callable(get_filter_cat_fn):
                filter_cat = await asyncio.to_thread(get_filter_cat_fn)
            elif filters_dir.is_dir():
                filter_cat = await asyncio.to_thread(FilterRuleCatalog.from_dir, filters_dir)
            templates = build_target_template_registry(
                catalog,
                builtin_overrides=builtin_overrides,
                template_catalog=tpl_cat if templates_dir.is_dir() else None,
                filter_rule_catalog=filter_cat,
            )
            templates_total_count = len(templates)
            if tab in ("active", "learned"):
                default_status = "all" if tab == "active" else "candidate"
                raw_status = (request.query_params.get("status") or default_status).strip().lower()
                active_status = (
                    raw_status
                    if raw_status in {"candidate", "active", "revoked", "denylisted", "all"}
                    else default_status
                )
                raw_target = (request.query_params.get("target") or "").strip()
                target_kind_filter: str | None = None
                target_id_filter: str | None = None
                selected_target_key = ""
                if raw_target:
                    try:
                        tk, tid = parse_target_key(raw_target)
                        target_kind_filter = tk
                        target_id_filter = tid
                        selected_target_key = f"{tk}:{tid}"
                    except ValueError:
                        pass
                query_status = None if active_status == "all" else active_status
                rules = await asyncio.to_thread(
                    store.list_learned_rules,
                    status=query_status,
                    target_kind=target_kind_filter,
                    target_id=target_id_filter,
                    limit=400,
                )
                learned_notice = (notice, notice_kind) if notice else None
                rendered_lexicon = render_learned_rules_page(
                    rules=rules,
                    templates=templates,
                    summary=summary,
                    active_status=active_status,
                    active_view="by_template" if tab == "active" else "list",
                    selected_target_key=selected_target_key,
                    notice=learned_notice,
                    base_url="/dashboard/presets",
                    embedded_tab=tab,
                    show_markdown_edit_links=principal.is_admin,
                )
                if tab == "active":
                    active_override_html = rendered_lexicon
                else:
                    learned_html = rendered_lexicon

        main = (
            _compact_page_head(
                title="标准模板与词库",
            )
            + render_presets_review_page(
                drafts,
                catalog.presets,
                active_tab=tab,
                can_review=can_review,
                notice=notice,
                notice_kind=notice_kind,
                notice_title=notice_title,
                notice_details=notice_details,
                status_counts=status_counts,
                learned_candidate_count=learned_candidate_count,
                templates_total_count=templates_total_count,
                active_override_html=active_override_html,
                learned_html=learned_html,
            )
        )
        ann_status, auto_open_ann, clear_ann_cookie = _librarian_announcement_state(
            request, principal, store
        )
        resp = _response(
            _page_frame(
                principal=principal,
                active="presets",
                main=main,
                footer="标准模板与词库",
                extra_css=extra_css,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/presets"),
                open_case_counts=_open_case_counts(store, principal),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
                announcement_status=ann_status,
                auto_open_announcements=auto_open_ann,
                site_branding=_site_branding_from_request(request, store),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )
        if clear_ann_cookie:
            _clear_login_announce_cookie(resp)
        return resp

    @router.post("/dashboard/presets/drafts/{draft_id}/save")
    async def mutate_preset_draft(request: Request, draft_id: int) -> Response:
        principal, error = await _auth(
            request,
            any_permissions=(PERM_REVIEW_PRESET, PERM_DRAFT_PRESET),
        )
        if error is not None or principal is None:
            return error or _plain_error(403, "permission denied")
        if not principal.is_admin and principal.department != "circulation":
            return _plain_error(403, "permission denied")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=24)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")
        if draft_id < 1 or draft_id > _MAX_SQLITE_INTEGER:
            return _redirect_presets("invalid", tab="draft")

        intent = form.get("intent", "save").strip().lower()
        if intent not in ("save", "publish", "reject"):
            return _redirect_presets("invalid", tab="draft")
        if intent in ("publish", "reject") and not principal.has_permission(PERM_REVIEW_PRESET):
            return _plain_error(403, "preset review permission required")

        raw_version = form.get("expected_updated_at_epoch")
        expected_updated_at_epoch = None
        if raw_version is not None:
            try:
                expected_updated_at_epoch = float(raw_version)
            except ValueError:
                return _redirect_presets("invalid", tab="draft")
            if not math.isfinite(expected_updated_at_epoch):
                return _redirect_presets("invalid", tab="draft")
        write_failure = "conflict" if expected_updated_at_epoch is not None else "not-found"

        if intent == "reject":
            async with preset_publish_lock:
                rejected = store.reject_preset_draft(
                    draft_id,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=expected_updated_at_epoch,
                )
            if rejected is None:
                return _redirect_presets(write_failure, tab="draft")
            log_info(
                "preset",
                "preset.rejected",
                f"驳回标准模板草稿 #{draft_id}",
                flow_stage="标准模板 → 草稿驳回",
                detail={
                    "draft_id": draft_id,
                    "preset_id": str(rejected.get("preset_id") or ""),
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_presets("rejected", tab="rejected")

        mode = form.get("mode", "create").strip().lower()
        if mode not in ("create", "merge"):
            mode = "create"
        target_preset_id = form.get("target_preset_id", "").strip()
        preset_id = form.get("preset_id", "").strip()
        if mode == "merge" and target_preset_id:
            preset_id = target_preset_id
        title = form.get("title", "").strip()
        raw_aliases = form.get("aliases", "")
        aliases = tuple(line.strip() for line in raw_aliases.splitlines() if line.strip())
        applicability = form.get("applicability", "").strip()
        body = form.get("body", "").strip()
        revision_note = (
            form.get("revision_note", "").replace("\r\n", "\n").replace("\r", "\n").strip()
        )
        if len(revision_note) > MAX_REVISION_NOTE_CHARS:
            return _redirect_presets("invalid", tab="draft")

        async with preset_publish_lock:
            updated = store.update_preset_draft(
                draft_id,
                mode=mode,
                target_preset_id=target_preset_id if mode == "merge" else "",
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                revision_note=revision_note,
                expected_updated_at_epoch=expected_updated_at_epoch,
            )
        if updated is None:
            return _redirect_presets(write_failure, tab="draft")

        if intent == "save":
            return _redirect_presets("saved", tab="draft")

        catalog = _active_preset_catalog(request)
        effective_auditor_fn = _resolve_preset_llm_fn(request, preset_auditor_llm_fn)
        live_prompt_catalog = _active_prompt_catalog(request, store)
        live_policy_catalog = _active_policy_catalog(request, store)
        audit_extra = _filter_supported_kwargs(
            audit_preset_for_publish,
            {"prompt_catalog": live_prompt_catalog, "policy_catalog": live_policy_catalog},
        )
        audit = await asyncio.to_thread(
            audit_preset_for_publish,
            mode=mode,
            target_preset_id=target_preset_id if mode == "merge" else "",
            preset_id=preset_id,
            title=title,
            aliases=aliases,
            applicability=applicability,
            body=body,
            catalog=catalog,
            revision_note=revision_note,
            llm_fn=effective_auditor_fn,
            **audit_extra,
        )
        async with preset_publish_lock:
            current = store.get_preset_draft(draft_id)
            if current is None:
                return _redirect_presets("not-found", tab="draft")
            if not _preset_draft_unchanged(current, updated):
                return _redirect_presets("conflict", tab="draft")

            if not audit.passed:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="rejected",
                    reasons=audit.reasons,
                    suggestion=audit.suggestion,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("ai-rejected", tab="draft", draft_id=draft_id)

            dynamic_dir = _dynamic_presets_dir(request, store)
            if dynamic_dir is None:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="passed",
                    reasons=audit.reasons,
                    suggestion=audit.suggestion,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("no-dir", tab="draft")

            corpus_dir, _, _, _, _, _ = _rag_paths_from_request(request, store)
            eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_dir)
            try:
                live_catalog = await asyncio.to_thread(
                    PresetCatalog.from_corpus_dirs,
                    eff_static,
                    eff_dynamic,
                )
            except (ValueError, OSError):
                return _redirect_presets("write-error", tab="draft")

            guardrail_extra = _filter_supported_kwargs(
                deterministic_preset_guardrails,
                {"policy_catalog": live_policy_catalog},
            )
            live_reasons = deterministic_preset_guardrails(
                mode=mode,
                target_preset_id=target_preset_id if mode == "merge" else "",
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                catalog=live_catalog,
                **guardrail_extra,
            )
            if live_reasons:
                reviewed = store.set_preset_draft_review(
                    draft_id,
                    ai_review_status="rejected",
                    reasons=tuple(live_reasons),
                    suggestion=DETERMINISTIC_AUDIT_SUGGESTION,
                    reviewed_by=principal.username,
                    expected_updated_at_epoch=float(updated["updated_at_epoch"]),
                )
                if reviewed is None:
                    return _redirect_presets("conflict", tab="draft")
                return _redirect_presets("ai-rejected", tab="draft", draft_id=draft_id)

            reviewed = store.set_preset_draft_review(
                draft_id,
                ai_review_status="passed",
                reasons=audit.reasons,
                suggestion=audit.suggestion,
                reviewed_by=principal.username,
                expected_updated_at_epoch=float(updated["updated_at_epoch"]),
            )
            if reviewed is None:
                return _redirect_presets("conflict", tab="draft")

            latest = store.get_preset_draft(draft_id)
            if latest is None:
                return _redirect_presets("not-found", tab="draft")
            if not _preset_draft_unchanged(latest, reviewed):
                return _redirect_presets("conflict", tab="draft")

            snapshot = await asyncio.to_thread(snapshot_dynamic_preset_files, dynamic_dir, preset_id)
            written_path: Path | None = None
            try:
                written_path = await asyncio.to_thread(
                    write_dynamic_preset,
                    dynamic_dir,
                    preset_id=preset_id,
                    title=title,
                    aliases=aliases,
                    applicability=applicability,
                    body=body,
                )
            except (OSError, ValueError):
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                return _redirect_presets("write-error", tab="draft")

            responder = _responder_from_request(request)
            try:
                await asyncio.to_thread(PresetCatalog.from_corpus_dirs, eff_static, eff_dynamic)
                if responder is not None and hasattr(responder, "reload_presets"):
                    await asyncio.to_thread(responder.reload_presets)
            except (ValueError, OSError) as exc:
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                return _redirect_presets(
                    "conflict" if isinstance(exc, ValueError) else "write-error",
                    tab="draft",
                )

            published = store.mark_preset_draft_published(
                draft_id,
                reviewed_by=principal.username,
                expected_updated_at_epoch=float(reviewed["updated_at_epoch"]),
            )
            if published is None:
                try:
                    await asyncio.to_thread(
                        restore_dynamic_preset_files,
                        dynamic_dir,
                        preset_id,
                        snapshot,
                        written_path,
                    )
                except OSError:
                    pass
                if responder is not None and hasattr(responder, "reload_presets"):
                    try:
                        await asyncio.to_thread(responder.reload_presets)
                    except Exception:
                        pass
                return _redirect_presets("conflict", tab="draft")
        log_info(
            "preset",
            "preset.published",
            f"发布标准模板 {preset_id} 并热重载生效",
            flow_stage="标准模板 → 发布热重载",
            detail={
                "draft_id": draft_id,
                "preset_id": preset_id,
                "mode": mode,
                "has_revision_note": bool(revision_note),
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_presets("published", tab="published")

    async def mutate_allowlist(request: Request, *, operation: str) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        account_id = form.get("account_id", "").strip()
        reader_id = form.get("reader_id", "").strip()
        if not _valid_identifier(account_id) or not _valid_identifier(reader_id):
            return _redirect_admin("invalid")
        if operation == "remove":
            if form.get("confirm") != "yes":
                return _redirect_admin("invalid")
            removed = store.remove_allowlist(reader_id, account_id=account_id)
            log_info(
                "dashboard",
                "allowlist.updated",
                f"管理员移除动态灰度名单读者（移除 {removed} 条）",
                flow_stage="灰度名单 → 管理员更新",
                detail={
                    "operation": "remove",
                    "account_id": account_id,
                    "reader_id": reader_id,
                    "removed": removed,
                    "operator": principal.username,
                },
                store=store,
            )
            return _redirect_admin("removed" if removed else "not-found")
        added = store.enroll_allowlist(
            account_id=account_id,
            reader_id=reader_id,
            source="admin",
        )
        log_info(
            "dashboard",
            "allowlist.updated",
            "管理员添加动态灰度名单读者" if added else "管理员刷新动态灰度名单读者",
            flow_stage="灰度名单 → 管理员更新",
            detail={
                "operation": "add",
                "account_id": account_id,
                "reader_id": reader_id,
                "added": bool(added),
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_admin("added" if added else "existing")

    @router.post("/dashboard/admin/allowlist/add")
    async def add_allowlist(request: Request) -> Response:
        return await mutate_allowlist(request, operation="add")

    @router.post("/dashboard/admin/allowlist/remove")
    async def remove_allowlist(request: Request) -> Response:
        return await mutate_allowlist(request, operation="remove")

    @router.post("/dashboard/admin/allowlist/remove-batch")
    async def remove_allowlist_batch(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request)
        if form is None:
            return _plain_error(400, "invalid form")
        store = _store_from_request(request)
        if store is None:
            return _plain_error(503, "dashboard data unavailable")

        confirms = form.get("confirm", [])
        if len(confirms) != 1 or confirms[0] != "yes":
            return _redirect_admin("invalid")
        raw_items = form.get("item", [])
        if not raw_items or len(raw_items) > 200:
            return _redirect_admin("invalid")

        targets: list[tuple[str, str]] = []
        for raw_item in raw_items:
            account_id, sep, reader_id = raw_item.partition("\t")
            account_id = account_id.strip()
            reader_id = reader_id.strip()
            if not sep or not _valid_identifier(account_id) or not _valid_identifier(reader_id):
                return _redirect_admin("invalid")
            targets.append((account_id, reader_id))

        removed_total = 0
        for account_id, reader_id in targets:
            removed_total += store.remove_allowlist(reader_id, account_id=account_id)
        log_info(
            "dashboard",
            "allowlist.updated",
            f"管理员批量移除动态灰度名单（移除 {removed_total} 条）",
            flow_stage="灰度名单 → 管理员更新",
            detail={
                "operation": "remove_batch",
                "requested": len(targets),
                "removed": removed_total,
                "operator": principal.username,
            },
            store=store,
        )
        return _redirect_admin("batch-removed" if removed_total > 0 else "not-found")

    def _model_registry_and_router_from_request(
        request: Request,
    ) -> tuple[ModelRegistry, UnifiedModelRouter]:
        reg = getattr(request.app.state, "model_registry", None)
        router_obj = getattr(request.app.state, "model_router", None)
        if isinstance(reg, ModelRegistry) and isinstance(router_obj, UnifiedModelRouter):
            return reg, router_obj
        root = Path(__file__).resolve().parents[1]
        store = _store_from_request(request)
        cfg_raw = os.environ.get("SUPPORT_MODELS_CONFIG_PATH", "").strip()
        if cfg_raw:
            cfg_path = Path(cfg_raw)
        elif store is not None and getattr(store, "db_path", None):
            cfg_path = Path(store.db_path).parent / "models.json"
        else:
            cfg_path = root / "data" / "models.json"
        if not isinstance(reg, ModelRegistry):
            reg = ModelRegistry(cfg_path)
            request.app.state.model_registry = reg
        if not isinstance(router_obj, UnifiedModelRouter):
            router_obj = UnifiedModelRouter(reg)
            request.app.state.model_router = router_obj
        return reg, router_obj

    def _eval_workspace_from_request(request: Request) -> EvalWorkspace:
        root = Path(__file__).resolve().parents[1]
        store = _store_from_request(request)
        responder = _responder_from_request(request)
        corpus_dir, dynamic_corpus_dir, dyn_presets, active_index_dir, runtime_index_dir, _ = (
            _rag_paths_from_request(request, store)
        )
        resolved_index_dir = (
            active_index_dir
            if active_index_dir is not None
            else (root / "rag-poc" / "index_v2")
        )
        if not resolved_index_dir.is_absolute() and not resolved_index_dir.exists():
            candidate_idx = root / resolved_index_dir
            if candidate_idx.exists():
                resolved_index_dir = candidate_idx

        templates_dir, filters_dir, _ = _extra_asset_paths_from_request(request, store)
        prompts_dir, policies_dir = _prompt_policy_dirs_from_request(request, store)
        existing = getattr(request.app.state, "eval_workspace", None)
        if isinstance(existing, EvalWorkspace):
            if getattr(request.app.state, "_eval_workspace_managed", False):
                if store is not None or responder is not None or (runtime_index_dir / "docstore.json").is_file():
                    with existing._lock:
                        existing.runtime_index_dir = runtime_index_dir
                        existing.dynamic_corpus_dir = dynamic_corpus_dir
                        existing.templates_dir = templates_dir
                        existing.filters_dir = filters_dir
                        if hasattr(existing, "prompts_dir"):
                            existing.prompts_dir = prompts_dir
                        if hasattr(existing, "policies_dir"):
                            existing.policies_dir = policies_dir
            return existing

        static_index_dir = resolved_index_dir
        if static_index_dir == runtime_index_dir:
            static_index_raw = os.environ.get("SUPPORT_INDEX_DIR", "rag-poc/index_v2").strip()
            static_index_dir = Path(static_index_raw) if static_index_raw else (root / "rag-poc" / "index_v2")
            if not static_index_dir.is_absolute() and not static_index_dir.exists():
                candidate_static = root / static_index_dir
                if candidate_static.exists():
                    static_index_dir = candidate_static

        _, model_router = _model_registry_and_router_from_request(request)
        runtime_dir = _eval_dir_from_request(request, store)
        resolved_corpus_dir = corpus_dir
        if not resolved_corpus_dir.is_absolute() and not resolved_corpus_dir.exists():
            candidate_corpus = root / resolved_corpus_dir
            if candidate_corpus.exists():
                resolved_corpus_dir = candidate_corpus
        db_path = Path(store.db_path) if store is not None and getattr(store, "db_path", None) else None
        eval_extra = _filter_supported_kwargs(
            EvalWorkspace.__init__,
            {"prompts_dir": prompts_dir, "policies_dir": policies_dir},
        )
        ws = EvalWorkspace(
            static_cases_path=eval_seed_cases_path(),
            runtime_dir=runtime_dir,
            corpus_dir=resolved_corpus_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            index_dir=static_index_dir,
            runtime_index_dir=runtime_index_dir,
            dynamic_presets_dir=dyn_presets,
            templates_dir=templates_dir,
            filters_dir=filters_dir,
            db_path=db_path,
            model_router=model_router,
            **eval_extra,
        )
        request.app.state.eval_workspace = ws
        request.app.state._eval_workspace_managed = True
        return ws

    def _count_eval_report_files(ws: EvalWorkspace) -> int:
        reports_dir = getattr(ws, "reports_dir", None)
        if not isinstance(reports_dir, Path) or not reports_dir.is_dir():
            return 0
        return min(20, sum(1 for _ in reports_dir.glob("*.json")))

    def _count_eval_cached_candidates(ws: EvalWorkspace) -> int:
        cand_path = getattr(ws, "candidates_path", None)
        if not isinstance(cand_path, Path) or not cand_path.is_file():
            return 0
        try:
            with cand_path.open(encoding="utf-8") as lines:
                return sum(1 for line in lines if line.strip())
        except OSError:
            return 0

    def _redirect_eval(
        result: str,
        *,
        tab: str = "runs",
        report_id: str = "",
        msg: str = "",
    ) -> RedirectResponse:
        params: list[str] = [f"tab={quote(tab, safe='')}"]
        if report_id:
            params.append(f"report_id={quote(report_id, safe='._-')}")
        if result:
            params.append(f"result={quote(result, safe='-_')}")
        if msg:
            params.append(f"msg={quote(msg[:180], safe='')}")
        return RedirectResponse(
            "/dashboard/eval?" + "&".join(params),
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    def _eval_notice(result: str, msg: str = "") -> tuple[str, str]:
        mapping: dict[str, tuple[str, str]] = {
            "det-pass": ("离线规则层（deterministic）评测已完成，全部门控通过。", "success"),
            "det-fail": ("离线规则层（deterministic）评测完成，存在未通过项，请查看下方明细。", "warn"),
            "started": ("在线评测任务已在后台启动，进度条将自动实时刷新。", "info"),
            "eval-done": ("在线评测任务已完成，已加载最新评测报告。", "success"),
            "eval-failed": (msg or "后台评测任务执行异常中断，请查看下方错误详情。", "error"),
            "busy": ("已有评测任务正在运行，请等待当前任务完成后再启动新任务。", "warn"),
            "saved": ("评测题已保存至统一题库并即时生效。", "success"),
            "deleted": ("已从题库移除该评测题。", "success"),
            "not-found": ("未找到指定的评测题。", "warn"),
            "scanned": ("已完成只读脱敏扫描，请审核下方候选样本。", "success"),
            "invalid": ("提交参数格式有误，请检查后重试。", "error"),
            "error": (msg or "操作执行失败，请检查配置或输入参数。", "error"),
        }
        if result in mapping:
            base_msg, kind = mapping[result]
            if msg and result != "error":
                return f"{base_msg}（{msg}）", kind
            return base_msg, kind
        return "", "info"

    def _parse_eval_fixture_from_form(
        form: Mapping[str, str], *, existing: EvalFixture = EvalFixture(),
    ) -> EvalFixture:
        def field_value(name: str, original: str) -> str:
            value = form.get(name, original).replace("\r\n", "\n").replace("\r", "\n").strip()
            # Browsers normalize textarea line endings during submission.
            return original if value == original.replace("\r\n", "\n").replace("\r", "\n") else value

        kind = form.get("fixture_kind", existing.kind).strip().lower()
        if kind == "active_clarification":
            oq = field_value("original_question", existing.original_question)
            cp = field_value("clarify_prompt", existing.clarify_prompt)
            if oq and cp:
                return EvalFixture(kind=kind, original_question=oq, clarify_prompt=cp)
        elif kind == "active_staff_case":
            summary = field_value("case_summary", existing.case_summary)
            case_status = form.get("case_status", existing.case_status).strip().lower()
            if case_status not in ("open", "replied"):
                case_status = "replied"
            messages = existing.recent_messages
            if summary and not messages:
                messages = ({"role": "reader", "content": summary},)
            for i in range(len(messages) - 1, -1, -1):
                msg = messages[i]
                if msg["role"] != "staff":
                    continue
                last_staff = field_value("last_staff_reply", msg["content"])
                if last_staff != msg["content"]:
                    replacement = ({**msg, "content": last_staff},) if last_staff else ()
                    messages = (*messages[:i], *replacement, *messages[i + 1:])
                break
            else:
                last_staff = field_value("last_staff_reply", "")
                if last_staff:
                    messages += ({"role": "staff", "content": last_staff},)
            if summary and messages:
                return EvalFixture(
                    kind=kind,
                    case_status=case_status,
                    case_summary=summary,
                    recent_messages=messages,
                )
        return EvalFixture()

    @router.get("/dashboard/eval", response_class=HTMLResponse)
    async def eval_workbench_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")

        ws = _eval_workspace_from_request(request)
        tab = (request.query_params.get("tab") or "runs").strip().lower()
        if tab not in ("runs", "cases", "sandbox", "candidates"):
            tab = "runs"
        report_id = (request.query_params.get("report_id") or "").strip()
        split_filter = (request.query_params.get("split") or "all").strip().lower()
        category_filter = (request.query_params.get("category") or "all").strip().lower()
        status_filter = (request.query_params.get("status") or "all").strip().lower()
        query_filter = (request.query_params.get("q") or "").strip()
        result_code = (request.query_params.get("result") or "").strip()
        result_msg = (request.query_params.get("msg") or "").strip()[:200]
        notice, notice_kind = _eval_notice(result_code, result_msg)

        cases = await asyncio.to_thread(ws.load_cases, split="all")
        corpus_gap_warnings: Sequence[str] = ()
        if tab == "cases":
            validation = await asyncio.to_thread(
                validate_eval_cases,
                cases,
                corpus_dir=ws.corpus_dir,
                dynamic_corpus_dir=ws.dynamic_corpus_dir,
                dynamic_presets_dir=ws.dynamic_presets_dir,
            )
            corpus_gap_warnings = validation.corpus_gap_warnings
        if tab == "runs":
            history_reports: Sequence[Mapping[str, Any]] = await asyncio.to_thread(ws.list_reports, limit=20)
            history_count: int | None = None
            active_report = await asyncio.to_thread(ws.load_report, report_id or None)
            running_job = ws.get_running_job()
        else:
            history_reports = ()
            history_count = await asyncio.to_thread(_count_eval_report_files, ws)
            active_report = None
            running_job = None

        if tab == "candidates":
            candidates: Sequence[Mapping[str, Any]] = await asyncio.to_thread(ws.load_cached_candidates)
            candidates_count: int | None = None
        else:
            candidates = ()
            candidates_count = await asyncio.to_thread(_count_eval_cached_candidates, ws)

        prefill_case: dict[str, Any] | None = None
        prefill_q = (request.query_params.get("prefill_q") or "").strip()
        prefill_action = (request.query_params.get("prefill_action") or "").strip()
        prefill_case_id = (request.query_params.get("prefill_case_id") or "").strip()
        if prefill_case_id:
            for item in cases:
                if item.case_id == prefill_case_id:
                    prefill_case = {
                        "case_id": item.case_id,
                        "split": item.split,
                        "category": "answer" if prefill_action == "answer" else item.category,
                        "intent_group": item.intent_group,
                        "question": item.question,
                        "msg_type": item.msg_type,
                        "event": item.event,
                        "expected_action": prefill_action or item.expected_action,
                        "expected_preset_ids": ", ".join(item.expected_preset_ids),
                        "evidence_file": item.evidence_refs[0].file_name if item.evidence_refs else "",
                        "evidence_section": item.evidence_refs[0].section_title if item.evidence_refs else "",
                        "must_include_any": "\n".join(" | ".join(g) for g in item.must_include_any),
                        "must_not_include": ", ".join(item.must_not_include),
                        "abstain_reason": "" if prefill_action == "answer" else item.abstain_reason,
                        "gap_topic": "" if prefill_action == "answer" else item.gap_topic,
                        "gap_keywords": "" if prefill_action == "answer" else ", ".join(item.gap_keywords),
                        "expect_staff_todo": (
                            "false"
                            if prefill_action == "answer"
                            else ("" if item.expect_staff_todo is None else str(item.expect_staff_todo).lower())
                        ),
                        "fixture": item.fixture.to_dict() if item.fixture.kind else {},
                    }
                    break
        elif prefill_q:
            max_case_num = 0
            for existing_item in cases:
                num_match = re.match(r"^(?:eval|dyn|custom)_(\d+)$", existing_item.case_id)
                if num_match is not None:
                    max_case_num = max(max_case_num, int(num_match.group(1)))
            next_num = max(max_case_num, len(cases)) + 1
            prefill_case = {
                "case_id": f"eval_{next_num:03d}",
                "split": "dev",
                "category": (
                    prefill_action
                    if prefill_action in ("answer", "clarify", "staff", "abstain")
                    else "staff"
                ),
                "intent_group": f"intake_{next_num:03d}",
                "question": prefill_q,
                "expected_action": prefill_action or "staff",
            }

        sandbox_defaults = {"question": query_filter} if (tab == "sandbox" and query_filter) else None
        main_html = render_eval_workbench(
            active_tab=tab,
            active_report=active_report,
            history_reports=history_reports,
            history_count=history_count,
            running_job=running_job,
            cases=cases,
            corpus_gap_warnings=corpus_gap_warnings,
            sandbox_form_defaults=sandbox_defaults,
            candidates=candidates,
            candidates_count=candidates_count,
            prefill_case=prefill_case,
            split_filter=split_filter,
            category_filter=category_filter,
            status_filter=status_filter,
            query_filter=query_filter,
            notice=notice,
            notice_kind=notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="eval",
                main=main_html,
                footer="评测工作台",
                script=_EVAL_PROGRESS_SCRIPT,
                extra_css=EVAL_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/eval"),
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_EVAL_SECURITY_HEADERS,
        )

    @router.get("/dashboard/eval/status")
    async def eval_status_json(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        ws = _eval_workspace_from_request(request)
        snapshot = await asyncio.to_thread(ws.get_job_status_snapshot)
        return JSONResponse(snapshot, headers=_SECURITY_HEADERS)

    @router.post("/dashboard/eval/run")
    async def eval_run_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        layer = form.get("layer", "deterministic").strip().lower()
        split = form.get("split", "all").strip().lower()
        try:
            retry_errors = int(form.get("retry_errors", "0").strip() or "0")
            concurrency = int(form.get("concurrency", "1").strip() or "1")
        except ValueError:
            return _redirect_eval("invalid", tab="runs")
        use_judge = form.get("use_judge", "").strip().lower() in ("1", "true", "on", "yes")
        try:
            report_id, _job = await asyncio.to_thread(
                ws.run_sync_or_start_job,
                layer=layer,
                split=split,
                retry_errors=retry_errors,
                concurrency=concurrency,
                use_judge=use_judge,
            )
        except RuntimeError:
            return _redirect_eval("busy", tab="runs")
        except ValueError as exc:
            return _redirect_eval("error", tab="runs", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="runs")

        if report_id is not None:
            loaded = await asyncio.to_thread(ws.load_report, report_id)
            code = "det-pass" if loaded and loaded.get("passed") else "det-fail"
            return _redirect_eval(code, tab="runs", report_id=report_id)
        return _redirect_eval("started", tab="runs")

    def _save_eval_case_from_form(ws: EvalWorkspace, form: Mapping[str, str]) -> None:
        with ws.case_bank_lock:
            case_id = form.get("case_id", "").strip()
            split = form.get("split", "dev").strip().lower()
            category = form.get("category", "answer").strip().lower()
            intent_group = form.get("intent_group", "").strip()
            question = form.get("question", "").strip()
            expected_action = form.get("expected_action", "answer").strip().lower()

            existing_case = next((item for item in ws.load_cases(split="all") if item.case_id == case_id), None)

            preset_ids = tuple(
                p.strip() for p in re.split(r"[,，\n]+", form.get("expected_preset_ids", "")) if p.strip()
            )
            ev_file = form.get("evidence_file", "").strip()
            ev_sec = form.get("evidence_section", "").strip()
            evidence_refs = existing_case.evidence_refs if existing_case is not None else ()
            if not ev_file or not ev_sec:
                evidence_refs = evidence_refs[1:]
            elif (
                not evidence_refs
                or evidence_refs[0].file_name != ev_file
                or evidence_refs[0].section_title != ev_sec
            ):
                evidence_refs = (EvidenceRef(file_name=ev_file, section_title=ev_sec), *evidence_refs[1:])
            must_include: list[tuple[str, ...]] = []
            for raw_line in form.get("must_include_any", "").splitlines():
                tokens = tuple(t.strip() for t in re.split(r"[|｜,，]+", raw_line) if t.strip())
                if tokens:
                    must_include.append(tokens)
            must_not = tuple(
                t.strip() for t in re.split(r"[,，\n]+", form.get("must_not_include", "")) if t.strip()
            )
            abstain_reason = form.get("abstain_reason", "").strip().lower()
            gap_topic = form.get("gap_topic", "").strip()
            gap_keywords = tuple(
                t.strip() for t in re.split(r"[,，\n]+", form.get("gap_keywords", "")) if t.strip()
            )
            todo_raw = form.get("expect_staff_todo", "").strip().lower()
            expect_staff_todo: bool | None = (
                True if todo_raw == "true" else (False if todo_raw == "false" else None)
            )
            existing_fixture = existing_case.fixture if existing_case is not None else EvalFixture()
            fixture = _parse_eval_fixture_from_form(form, existing=existing_fixture)
            if not fixture.kind and form.get("fixture_kind", existing_fixture.kind).strip() not in ("", "none"):
                raise ValueError("请填写所选多轮状态夹具的必填字段")
            case = EvalCase(
                case_id=case_id,
                split=split,
                category=category,
                intent_group=intent_group,
                question=question,
                expected_action=expected_action,
                msg_type=form.get("msg_type", existing_case.msg_type if existing_case is not None else "text").strip() or "text",
                event=form.get("event", existing_case.event if existing_case is not None else "").strip(),
                expected_filter_category=(
                    existing_case.expected_filter_category if existing_case is not None else ""
                ),
                expect_exact_alias=(
                    existing_case.expect_exact_alias if existing_case is not None else None
                ),
                expected_preset_ids=preset_ids,
                evidence_refs=evidence_refs,
                must_include_any=tuple(must_include),
                must_not_include=must_not,
                abstain_reason=abstain_reason,
                gap_topic=gap_topic,
                gap_keywords=gap_keywords,
                expect_staff_todo=expect_staff_todo,
                fixture=fixture,
                reference_points=(
                    existing_case.reference_points if existing_case is not None else ()
                ),
                notes=existing_case.notes if existing_case is not None else "",
            )
            if not case.case_id or not case.intent_group:
                raise ValueError("题号和意图组为必填项")
            if case.msg_type == "text" and not case.question:
                raise ValueError("文本消息必须填写测试问题正文")
            ws.save_case(case)

    @router.post("/dashboard/eval/cases/save")
    async def eval_save_case_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=32)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)

        try:
            await asyncio.to_thread(_save_eval_case_from_form, ws, form)
        except ValueError as exc:
            return _redirect_eval("error", tab="cases", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="cases")
        return _redirect_eval("saved", tab="cases")

    @router.post("/dashboard/eval/cases/delete")
    async def eval_delete_case_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        case_id = form.get("case_id", "").strip()
        removed = await asyncio.to_thread(ws.delete_case, case_id)
        return _redirect_eval("deleted" if removed else "not-found", tab="cases")

    @router.get("/dashboard/eval/cases/export")
    async def eval_export_cases_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        ws = _eval_workspace_from_request(request)
        payload = await asyncio.to_thread(ws.export_cases_jsonl)
        stamp = datetime.now(_UTC8).strftime("%Y%m%d-%H%M%S")
        headers = {
            **_EVAL_SECURITY_HEADERS,
            "Content-Disposition": f'attachment; filename="eval-cases-{stamp}.jsonl"',
        }
        return Response(
            content=payload.encode("utf-8"),
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )

    @router.post("/dashboard/eval/sandbox", response_class=HTMLResponse)
    async def eval_sandbox_action(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=20)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        question = form.get("question", "").strip()
        msg_type = form.get("msg_type", "text").strip().lower() or "text"
        event = form.get("event", "").strip()
        fixture = _parse_eval_fixture_from_form(form)
        responder = _responder_from_request(request)
        dc = getattr(responder, "decision_client", None) if responder is not None else None
        kr = getattr(responder, "knowledge_responder", None) if responder is not None else None

        sandbox_result = await asyncio.to_thread(
            ws.run_sandbox_probe,
            question=question,
            msg_type=msg_type,
            event=event,
            fixture=fixture,
            decision_client=dc,
            knowledge_responder=kr,
        )
        cases = await asyncio.to_thread(ws.load_cases, split="all")
        history_count = await asyncio.to_thread(_count_eval_report_files, ws)
        candidates_count = await asyncio.to_thread(_count_eval_cached_candidates, ws)
        sandbox_err = (
            str(sandbox_result.get("error") or "").strip()
            if isinstance(sandbox_result, Mapping)
            else ""
        )
        sandbox_notice = (
            f"沙盒执行异常：{sandbox_err}"
            if sandbox_err
            else "沙盒试跑已完成（全流程隔离临时库，未写入生产库且未向微信发信）。"
        )
        sandbox_notice_kind = "error" if sandbox_err else "info"
        main_html = render_eval_workbench(
            active_tab="sandbox",
            history_count=history_count,
            cases=cases,
            corpus_gap_warnings=(),
            sandbox_result=sandbox_result,
            sandbox_form_defaults=dict(form),
            candidates_count=candidates_count,
            notice=sandbox_notice,
            notice_kind=sandbox_notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="eval",
                main=main_html,
                footer="评测工作台",
                script=_EVAL_PROGRESS_SCRIPT,
                extra_css=EVAL_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path="/dashboard/eval?tab=sandbox",
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_EVAL_SECURITY_HEADERS,
        )

    @router.post("/dashboard/eval/candidates/scan")
    async def eval_scan_candidates_action(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        ws = _eval_workspace_from_request(request)
        try:
            days = int(form.get("days", "7").strip() or "7")
            limit = int(form.get("limit", "100").strip() or "100")
            min_conf = float(form.get("min_confidence", "0.75").strip() or "0.75")
            summary = await asyncio.to_thread(
                ws.scan_candidates,
                days=days,
                limit=limit,
                min_confidence=min_conf,
            )
        except ValueError as exc:
            return _redirect_eval("error", tab="candidates", msg=str(exc))
        except Exception:
            return _redirect_eval("error", tab="candidates")
        return _redirect_eval(
            "scanned",
            tab="candidates",
            msg=f"共提取 {summary.get('exported_count', 0)} 条去重脱敏样本",
        )

    def _redirect_models(result: str, *, msg: str = "", editor: tuple[str, str] | None = None) -> RedirectResponse:
        params = [f"result={quote(result, safe='-_')}"]
        if editor:
            params.append(f"{editor[0]}={quote(editor[1][:64], safe='')}")
        if msg:
            params.append(f"msg={quote(msg[:200], safe='')}")
        return RedirectResponse(
            "/dashboard/admin/models?" + "&".join(params),
            status_code=303,
            headers=_SECURITY_HEADERS,
        )

    def _models_notice(result: str, msg: str = "") -> tuple[str, str]:
        mapping: dict[str, tuple[str, str]] = {
            "slots-saved": ("业务槽位主备组合已写入 models.json 并立即热生效。", "success"),
            "model-saved": ("模型配置已保存至 models.json 并立即热生效。", "success"),
            "model-provider-saved": ("自定义提供商与模型配置已同时保存至 models.json 并立即热生效。", "success"),
            "model-deleted": ("模型已删除，关联槽位已自动清理。", "success"),
            "provider-saved": ("提供商配置已保存（密钥以 0600 权限受限落盘，永不明文回显）。", "success"),
            "provider-deleted": ("提供商已删除。", "success"),
            "error": (msg or "保存失败，请检查表单字段与引用关系。", "error"),
        }
        if result in mapping:
            text, kind = mapping[result]
            if msg and result != "error":
                return f"{text}（{msg}）", kind
            return text, kind
        return "", "info"

    @router.get("/dashboard/admin/models", response_class=HTMLResponse)
    async def admin_models_page(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        reg, _ = _model_registry_and_router_from_request(request)
        cfg = await asyncio.to_thread(reg.get_config)
        edit_provider = (request.query_params.get("edit_provider") or "").strip()
        edit_model = (request.query_params.get("edit_model") or "").strip()
        open_provider_editor = (request.query_params.get("new_provider") or "").strip().lower() in {"1", "true", "yes"}
        open_model_editor = (request.query_params.get("new_model") or "").strip().lower() in {"1", "true", "yes"}
        result_code = (request.query_params.get("result") or "").strip()
        result_msg = (request.query_params.get("msg") or "").strip()[:200]
        notice, notice_kind = _models_notice(result_code, result_msg)
        main_html = render_models_config_page(
            config=cfg,
            config_path=str(reg.config_path),
            edit_provider_id=edit_provider,
            edit_model_id=edit_model,
            open_provider_editor=open_provider_editor,
            open_model_editor=open_model_editor,
            edit_slot=request.query_params.get("edit_slot", ""),
            notice=notice,
            notice_kind=notice_kind,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="models",
                main=main_html,
                footer="模型配置",
                extra_css=MODELS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path=_current_path_from_request(request, default="/dashboard/admin/models"),
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    async def _maybe_activate_tier2_knowledge(
        request: Request, router_obj: UnifiedModelRouter
    ) -> None:
        responder = _responder_from_request(request)
        if responder is None or getattr(responder, "knowledge_responder", None) is not None:
            return
        if not getattr(responder, "tier2_enabled", True):
            return
        reload_fn = getattr(responder, "reload_knowledge_index", None)
        if not callable(reload_fn):
            return
        if not await asyncio.to_thread(router_obj.is_slot_ready, SLOT_RAG_EMBEDDING):
            return
        store = _store_from_request(request)
        _, _, _, active_index_dir, _, _ = _rag_paths_from_request(request, store)
        if active_index_dir is None or not (active_index_dir / "docstore.json").is_file():
            return
        try:
            await asyncio.to_thread(reload_fn, active_index_dir)
        except Exception as exc:
            _LOGGER.warning("Tier 2 knowledge hot-activation failed: reason=%s", type(exc).__name__)

    @router.post("/dashboard/admin/models/slots")
    async def admin_models_save_slots(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=64)
        if form is None:
            return _plain_error(400, "invalid form")
        raw_slots: dict[str, dict[str, Any]] = {}
        for slot_name in CANONICAL_SLOTS:
            primary = form.get(f"slot_{slot_name}_primary")
            if primary is None:
                continue
            primary = primary.strip()
            fb1 = form.get(f"slot_{slot_name}_fallback1", "").strip()
            fb2 = form.get(f"slot_{slot_name}_fallback2", "").strip()
            fallbacks = [x for x in (fb1, fb2) if x and x != primary]
            raw_slots[slot_name] = {"primary": primary, "fallbacks": fallbacks}
        if not raw_slots:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        current_slots = (await asyncio.to_thread(reg.get_config)).slots
        for slot_name, raw_slot in raw_slots.items():
            current_slot = current_slots.get(slot_name)
            if current_slot is not None:
                raw_slot["fallbacks"].extend(current_slot.fallbacks[2:])
        try:
            await asyncio.to_thread(reg.update_slots, raw_slots)
        except Exception as exc:
            editor = ("edit_slot", next(iter(raw_slots))) if len(raw_slots) == 1 else None
            return _redirect_models("error", msg=str(exc) if isinstance(exc, ValueError) else "", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        log_info(
            "models",
            "models.updated",
            "管理员更新模型槽位路由配置并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={"target": "slots", "operator": principal.username},
            store=_store_from_request(request),
        )
        return _redirect_models("slots-saved")

    @router.post("/dashboard/admin/models/model/save")
    async def admin_models_save_model(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form_multidict(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=48)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)

        def _first(key: str, default: str = "") -> str:
            vals = form.get(key)
            return vals[0].strip() if vals else default

        def _first_raw(key: str, default: str = "") -> str:
            vals = form.get(key)
            return vals[0] if vals else default

        edit_id = _first("edit_id")
        editor = ("edit_model", edit_id) if edit_id else ("new_model", "1")
        caps = [c.strip().lower() for c in form.get("cap", []) if c.strip()]
        enabled = _first("enabled", "") in ("1", "true", "on", "yes")
        provider_id = _first("provider_id")
        raw_model = {
            "id": _first("id"),
            "name": _first("name") or _first("id") or _first("model_name"),
            "provider_id": provider_id,
            "model_name": _first("model_name"),
            "capabilities": caps or ["chat"],
            "reasoning_effort": _first("reasoning_effort", "default") or "default",
            "reasoning_style": _first("reasoning_style", "openai_reasoning_effort") or "openai_reasoning_effort",
            "timeout_seconds": _first("timeout_seconds") or None,
            "temperature": _first("temperature") or None,
            "enabled": enabled,
        }

        cp_id = _first("custom_provider_id")
        cp_name = _first("custom_provider_name")
        cp_protocol = _first("custom_provider_protocol", "openai_chat").lower() or "openai_chat"
        cp_base_url = _first("custom_provider_base_url")
        cp_api_key_raw = _first_raw("custom_provider_api_key")
        cp_timeout = _first("custom_provider_timeout_seconds")
        cp_max_conc = _first("custom_provider_max_concurrency")
        has_custom_input = any(
            (cp_id, cp_name, cp_base_url, cp_api_key_raw.strip(), cp_timeout, cp_max_conc)
        )

        if provider_id == CUSTOM_PROVIDER_SENTINEL or (not provider_id and has_custom_input):
            provider_raw = {
                "id": cp_id,
                "name": cp_name,
                "protocol": cp_protocol,
                "base_url": cp_base_url,
                "api_key": cp_api_key_raw,
                "default_timeout_seconds": cp_timeout or None,
                "max_concurrency": cp_max_conc or None,
                "enabled": True,
            }
            try:
                saved_cfg = await asyncio.to_thread(
                    reg.upsert_model_with_custom_provider,
                    provider_raw=provider_raw,
                    model_raw=raw_model,
                )
            except ValueError as exc:
                return _redirect_models("error", msg=str(exc), editor=editor)
            except Exception:
                return _redirect_models("error", editor=editor)
            await _maybe_activate_tier2_knowledge(request, router_obj)
            saved_model = saved_cfg.models[-1] if saved_cfg.models else None
            saved_model_id = saved_model.id if saved_model else raw_model["id"]
            saved_provider_id = saved_model.provider_id if saved_model else cp_id
            log_info(
                "models",
                "models.updated",
                f"管理员保存自定义提供商 {saved_provider_id} 与模型 {saved_model_id} 并热生效",
                flow_stage="模型配置 → 热更新生效",
                detail={
                    "target": "model_with_provider",
                    "model_id": saved_model_id,
                    "provider_id": saved_provider_id,
                    "protocol": cp_protocol,
                    "operator": principal.username,
                },
                store=_store_from_request(request),
            )
            return _redirect_models("model-provider-saved")

        if has_custom_input:
            return _redirect_models(
                "error",
                msg="若要使用自定义提供商，请将「所属提供商」切换为「+ 自定义新提供商」，或清空下方自定义提供商字段。",
                editor=editor,
            )

        try:
            saved_cfg = await asyncio.to_thread(reg.upsert_model, raw_model)
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc), editor=editor)
        except Exception:
            return _redirect_models("error", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        saved_model_id = saved_cfg.models[-1].id if saved_cfg.models else raw_model["id"]
        log_info(
            "models",
            "models.updated",
            f"管理员保存模型配置 {saved_model_id} 并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={
                "target": "model",
                "model_id": saved_model_id,
                "provider_id": raw_model["provider_id"],
                "operator": principal.username,
            },
            store=_store_from_request(request),
        )
        return _redirect_models("model-saved")

    @router.post("/dashboard/admin/models/model/delete")
    async def admin_models_delete_model(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, _ = _model_registry_and_router_from_request(request)
        try:
            await asyncio.to_thread(reg.delete_model, form.get("model_id", "").strip())
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc))
        except Exception:
            return _redirect_models("error")
        return _redirect_models("model-deleted")

    @router.post("/dashboard/admin/models/provider/save")
    async def admin_models_save_provider(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_RICH_FORM_BYTES, max_fields=16)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        provider_id_clean = form.get("id", "").strip()
        edit_id = form.get("edit_id", "").strip()
        editor = ("edit_provider", edit_id) if edit_id else ("new_provider", "1")
        protocol = form.get("protocol", "openai_chat").strip().lower()
        try:
            timeout_raw = form.get("default_timeout_seconds", "").strip()
            max_conc_raw = form.get("max_concurrency", "").strip()
            if timeout_raw:
                try:
                    default_timeout = float(timeout_raw)
                except ValueError:
                    raise ValueError("默认超时秒数无效") from None
            else:
                default_timeout = 3.0 if protocol == "systemone" else 20.0
            if max_conc_raw:
                try:
                    max_concurrency: int | None = int(max_conc_raw)
                except ValueError:
                    raise ValueError("最大并发数必须为整数") from None
            else:
                max_concurrency = None
            enabled = form.get("enabled", "").strip().lower() in ("1", "true", "on", "yes")
            saved_cfg = await asyncio.to_thread(
                reg.upsert_provider,
                provider_id=provider_id_clean,
                name=form.get("name", "").strip(),
                protocol=protocol,
                base_url=form.get("base_url", "").strip(),
                api_key=form.get("api_key", ""),
                default_timeout_seconds=default_timeout,
                max_concurrency=max_concurrency,
                enabled=enabled,
            )
        except ValueError as exc:
            err_msg = str(exc)
            if err_msg == "changing provider base_url or protocol requires re-entering api_key":
                err_msg = "修改提供商的 Base URL 域名/端口或接入协议时，请重新填写 API Key（安全保护：防止原密钥发往新地址）。"
            return _redirect_models("error", msg=err_msg, editor=editor)
        except Exception:
            return _redirect_models("error", editor=editor)
        await _maybe_activate_tier2_knowledge(request, router_obj)
        saved_provider_id = (
            provider_id_clean
            or (saved_cfg.providers[-1].id if saved_cfg.providers else "")
        )
        log_info(
            "models",
            "models.updated",
            f"管理员保存模型服务商 {saved_provider_id} 并热生效",
            flow_stage="模型配置 → 热更新生效",
            detail={
                "target": "provider",
                "provider_id": saved_provider_id,
                "protocol": protocol,
                "operator": principal.username,
            },
            store=_store_from_request(request),
        )
        return _redirect_models("provider-saved")

    @router.post("/dashboard/admin/models/provider/delete")
    async def admin_models_delete_provider(request: Request) -> Response:
        _, error = await _auth(request, require_admin=True)
        if error is not None:
            return error
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, _ = _model_registry_and_router_from_request(request)
        try:
            await asyncio.to_thread(reg.delete_provider, form.get("provider_id", "").strip())
        except ValueError as exc:
            return _redirect_models("error", msg=str(exc))
        except Exception:
            return _redirect_models("error")
        return _redirect_models("provider-deleted")

    @router.post("/dashboard/admin/models/probe", response_class=HTMLResponse)
    async def admin_models_probe(request: Request) -> Response:
        principal, error = await _auth(request, require_admin=True)
        if error is not None or principal is None:
            return error or _plain_error(403, "administrator access required")
        if not _csrf_valid(request, settings):
            return _plain_error(403, "same-origin request required")
        form = await _read_form(request, max_bytes=_MAX_FORM_BYTES, max_fields=8)
        if form is None:
            return _plain_error(400, "invalid form")
        reg, router_obj = _model_registry_and_router_from_request(request)
        model_id = form.get("model_id", "").strip()
        probe_res = await asyncio.to_thread(router_obj.probe_model, model_id)
        cfg = await asyncio.to_thread(reg.get_config)
        main_html = render_models_config_page(
            config=cfg,
            config_path=str(reg.config_path),
            probe_result=probe_res,
            current_username=principal.username,
        )
        return _response(
            _page_frame(
                principal=principal,
                active="models",
                main=main_html,
                footer="模型配置",
                extra_css=MODELS_EXTRA_CSS,
                theme=_theme_from_request(request),
                current_path="/dashboard/admin/models",
                open_case_counts=_open_case_counts(_store_from_request(request)),
                staff_feedback_badge_count=_staff_feedback_badge_count(principal, _store_from_request(request)),
                site_branding=_site_branding_from_request(request, _store_from_request(request)),
            ),
            headers=_PAGE_SECURITY_HEADERS,
        )

    return router


router = create_dashboard_router(
    admin_password=os.environ.get("SUPPORT_DASHBOARD_ADMIN_PASSWORD", ""),
    librarian_password=os.environ.get("SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD", ""),
    public_origin=os.environ.get("SUPPORT_DASHBOARD_PUBLIC_ORIGIN", ""),
    sso_enabled=env_bool("SUPPORT_DASHBOARD_SSO_ENABLED"),
)
