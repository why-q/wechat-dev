"""Admin RAG document catalog, Markdown upload/staging, and Reading Room SSR renderer.

Inspects all knowledge layers without invoking embedding/LLM APIs:
- Tier 2 (`0.*.md`) corpus docs + real indexed chunk cards from ``index_v2/docstore.json``
- Tier 1 (`1.*.md`) fixed-answer preset cards (static repo + runtime dynamic presets)
- Background (`9.*.md`) reference documents
- Staged/uploaded `.md` documents in ``SUPPORT_ARTICLES_DIR`` (isolated from live RAG index)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4
import zipfile

from .articles import (
    ArticleArchiveStore,
    MANIFEST_STATE_DELETED,
    MANIFEST_STATE_PROMOTED,
    MANIFEST_STATE_STAGED,
    _COLLAPSE_DASH_RE,
    _SAFE_SLUG_STRIP_RE,
    _TOMBSTONE_STATES,
    _StagedArchiveBudget,
    _backup_archive_file,
    _coerce_int,
    _normalize_article_url,
    _remove_archive_file,
    _restore_archive_file,
    _staged_markdown_stats,
)
from .assets_migration import (
    resolve_active_corpus_dirs,
    resolve_active_presets_dirs,
)
from .dashboard_controls import action_dialog, compact_item
from .eval_schema import DEFAULT_EVAL_CASES_PATH, load_eval_cases
from .filter_rules import (
    REQUIRED_SYSTEM_FILTER_RULE_IDS,
    FilterLoadError,
    FilterRuleCatalog,
    FilterRuleDocument,
    FilterRuleValidation,
    VALID_FILTER_CATEGORIES,
    render_filter_rule_markdown,
    validate_filter_rule_markdown,
)
from .filters import classify_message
from .knowledge import _chunk_sections_pure_python
from .obsidian_cleaner import (
    clean_obsidian_clipper_markdown,
    safe_obsidian_output_filename,
)
from .policies import (
    MAX_POLICY_FILE_BYTES,
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    PolicyCatalog,
    PolicyDocument,
    PolicyLoadError,
    PolicyMarkdownValidation,
    render_policy_markdown,
    validate_policy_markdown,
)
from .preset_workflow import deterministic_preset_guardrails, preset_pii_and_oneoff_guardrails
from .presets import (
    PresetCatalog,
    PresetDocument,
    _extract_preset_id,
    _fallback_parse_yaml_mapping,
    normalize_alias_text,
    render_preset_markdown,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
    split_frontmatter,
    write_dynamic_preset,
)
from .prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    SYSTEM_PROMPT_MAP,
    PromptCatalog,
    PromptDocument,
    PromptLoadError,
    PromptMarkdownValidation,
    render_prompt_markdown,
    validate_prompt_markdown,
)
from .shared import FRONTMATTER_RE, atomic_write_text, escape_html, render_notice_html
from .templates import (
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    TemplateCatalog,
    TemplateDocument,
    TemplateLoadError,
    TemplateMarkdownValidation,
    render_template_markdown,
    template_body_byte_limit,
    validate_template_markdown,
)

_LOGGER = logging.getLogger(__name__)

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None

_YAML_ERRORS: tuple[type[BaseException], ...] = (_yaml.YAMLError,) if _yaml is not None else ()
_FILE_PARSE_ERRORS: tuple[type[BaseException], ...] = (
    *_YAML_ERRORS,
    UnicodeDecodeError,
    OSError,
    ValueError,
)

_FENCE_LINE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_NO_SPACE_RE = re.compile(r"^(?:##{1,5}[^\s#]|#[^\s#\d])")
_HEADING_TOO_DEEP_RE = re.compile(r"^#{7,}(?:\s|$)")
_THEMATIC_BREAK_ASTERISK_RE = re.compile(r"^[ \t]{0,3}(?:\*[ \t]*){3,}$")
_INLINE_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]*)\)")
_UNSAFE_AUTOLINK_RE = re.compile(r"<\s*(?:javascript|data|vbscript)\s*:[^>]*>", re.IGNORECASE)
_DANGEROUS_HTML_RE = re.compile(r"<\s*/?\s*(script|iframe|style|object|embed)\b", re.IGNORECASE)
_PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,64}$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_FM_EMPTY_CONTENT_TRUE_RE = re.compile(
    r"^([ \t]*empty_content[ \t]*:[ \t]*)(?:true|yes|on)([ \t]*(?:#.*)?\r?)$",
    re.IGNORECASE | re.MULTILINE,
)

MAX_PRESET_FILE_BYTES = 64 * 1024
_MAX_PRESET_WECHAT_BYTES = 1800


UTC_PLUS_8 = timezone(timedelta(hours=8))

VALID_RAG_TABS = frozenset(
    {"all", "tier2", "presets", "templates", "filters", "prompts", "policies", "background", "staged"}
)
VALID_UPLOAD_LAYERS = frozenset(
    {"staged", "auto", "tier2", "presets", "templates", "filters", "prompts", "policies", "background"}
)
VALID_EXPORT_SCOPES = frozenset(
    {"all", "corpus", "presets", "templates", "filters", "prompts", "policies"}
)

_PROMPT_CLASSIFY_KEYS = frozenset(
    {
        "route_instructions",
        "route_criteria",
        "preset_instructions",
        "preset_item_template",
        "preset_none_criteria",
        "case_relation_instructions",
        "case_relation_criteria",
        "clarify_allowed_rule",
        "clarify_exhausted_rule",
        "extra_ctx_template",
        "prompt_role",
        "prompt_type",
    }
)
_POLICY_CLASSIFY_KEYS = frozenset(
    {
        "min_pattern_len",
        "max_pattern_len",
        "max_regex_len",
        "personal_case_patterns",
        "hard_safety_block_patterns",
        "incident_or_error_block_patterns",
        "official_phone_patterns",
        "eval_preserve_phone_patterns",
        "official_emails",
        "official_email_domains",
        "official_email_domain_prefixes",
        "one_off_phrases",
        "chrome_patterns",
        "unambiguous_credit_roles",
        "casual_paren_fillers",
        "plain_list_headings",
        "excluded_pseudo_headings",
        "site_name",
        "organization_name",
        "footer_brand",
        "login_title",
        "default_source_url",
        "long_citation_with_section",
        "long_citation_url_only",
        "patterns",
    }
)
HIGH_RISK_FILTER_CATEGORIES = frozenset({"emergency", "feedback", "closing_ack", "wechat_placeholder"})
MAX_UPLOAD_FILE_BYTES = 512 * 1024
MAX_UPLOAD_BATCH_FILES = 20
_STAGED_ARCHIVE_FULL = "暂存目录已达容量上限，请先分流或移除暂存文档。"
MAX_ZIP_IMPORT_FILES = 100
MAX_ZIP_IMPORT_TOTAL_BYTES = 8 * 1024 * 1024
_MAX_ZIP_IMPORT_DIRECTORY_BYTES = 1024 * 1024
_MAX_ZIP_IMPORT_ENTRIES = 1024
_ZIP_DIRECTORY_HEADER = struct.Struct("<28x3H12x")  # Filename, extra field, and comment lengths.

_FILTER_CATEGORY_META: dict[str, tuple[str, str]] = {
    "emergency": ("紧急事件", "urgent"),
    "feedback": ("意见反馈", "teal"),
    "greeting": ("纯问候语", "good"),
    "invalid": ("噪音忽略", "muted"),
    "closing_ack": ("结案致谢", "muted"),
    "wechat_placeholder": ("微信占位符", "muted"),
    "same_case_fallback": ("工单续接兜底", "ochre"),
}

_ORIGIN_LABELS: dict[str, str] = {
    "obsidian_clipper": "Obsidian 清洗上传",
    "manual_upload": "手动原样上传",
    "freepublish": "公众号发布同步",
    "material": "公众号素材同步",
    "local_file": "暂存目录文件",
}

RAG_DRAWER_SCRIPT: str = (
    "(function(){"
    """
    function preventCancel(event) { event.preventDefault(); }
    async function loadEditor(dialog, url, form, submitter) {
        const status = dialog.querySelector('[data-editor-status]');
        if (dialog.hasAttribute('aria-busy')) return;
        dialog.setAttribute('aria-busy', 'true');
        status.textContent = form ? '正在提交…' : '正在加载编辑器…';
        const options = {cache: 'no-store'};
        if (form) {
            options.method = 'POST';
            options.body = new URLSearchParams(new FormData(form, submitter));
            form.inert = true;
            dialog.querySelector('[data-action-close]').disabled = true;
            dialog.addEventListener('cancel', preventCancel);
        }
        try {
            let response = await fetch(url, options);
            const result = new URL(response.url);
            if (form && response.redirected && result.pathname === location.pathname) {
                const query = new URLSearchParams(location.search).get('q');
                if (query) {
                    result.searchParams.set('q', query);
                    response = await fetch(result, {cache: 'no-store'});
                }
                const page = new DOMParser().parseFromString(await response.text(), 'text/html');
                const main = page.querySelector('#main-content');
                if (!main?.querySelector('.rag-toolbar')) throw new Error('Missing document list');
                if (!dialog.isConnected) return;
                dialog.close();
                document.getElementById('main-content').replaceWith(main);
                window.dispatchEvent(new CustomEvent('dashboard:content-swapped', {detail: {url: location.href}}));
                return;
            }
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const editor = page.querySelector('#rag-markdown-editor > .dashboard-grid');
            if (!editor) throw new Error('Editor markup missing');
            editor.setAttribute('data-rag-inline-editor', '');
            dialog.querySelector('[data-rag-inline-editor], [data-rag-create-url]').replaceWith(editor);
            status.textContent = '';
            dialog.scrollTop = 0;
        } catch (error) {
            status.textContent = form ? '无法确认提交结果，草稿已保留。请先核对保存状态。' : '编辑器加载失败，请重新打开弹窗。';
        } finally {
            if (form) {
                form.inert = false;
                dialog.querySelector('[data-action-close]').disabled = false;
                dialog.removeEventListener('cancel', preventCancel);
            }
            dialog.removeAttribute('aria-busy');
        }
    }
    document.addEventListener('toggle', function(event) {
        const dialog = event.target;
        if (!dialog.matches('dialog.action-dialog[open]')) return;
        const loader = dialog.querySelector('[data-rag-create-url]');
        if (loader) loadEditor(dialog, loader.dataset.ragCreateUrl);
    }, true);
    document.addEventListener('submit', function(event) {
        const form = event.target;
        if (!form.closest('[data-rag-inline-editor]') || !form.querySelector('.rag-editor-textarea')) return;
        event.preventDefault();
        loadEditor(form.closest('dialog'), form.getAttribute('action'), form, event.submitter);
    });
    document.addEventListener('click', function(event) {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const edit = event.target.closest('a[data-rag-edit]');
        if (edit) {
            event.preventDefault();
            const dialog = document.getElementById('rag-edit-dialog').content.firstElementChild.cloneNode(true);
            document.getElementById('main-content').append(dialog);
            dialog.addEventListener('close', () => dialog.remove(), {once: true});
            dialog.showModal();
            loadEditor(dialog, edit.href);
            return;
        }
        const back = event.target.closest('[data-rag-inline-editor] .rag-editor-back, [data-rag-inline-editor] .rag-editor-actions a:not([target="_blank"])');
        if (back) {
            event.preventDefault();
            back.closest('dialog').close();
        }
    });
    """
    "function initBatchScopes(){"
    "var scopes=[].slice.call(document.querySelectorAll('[data-rag-batch-scope]'));"
    "scopes.forEach(function(scope){"
    "var allCb=scope.querySelector('.rag-batch-select-all');"
    "var checks=[].slice.call(scope.querySelectorAll('.rag-batch-check'));"
    "var countEls=[].slice.call(scope.querySelectorAll('.rag-batch-selected-count'));"
    "var batchDets=[].slice.call(scope.querySelectorAll('.rag-batch-details'));"
    "var batchBtns=[].slice.call(scope.querySelectorAll('.rag-batch-action-btn'));"
    "if(!allCb||!checks.length||allCb.dataset.ragBound==='1')return;"
    "allCb.dataset.ragBound='1';"
    "function syncSel(){"
    "var n=checks.filter(function(x){return x.checked;}).length;"
    "allCb.checked=n===checks.length;"
    "allCb.indeterminate=n>0&&n<checks.length;"
    "countEls.forEach(function(el){el.textContent=n?' ('+n+')':'';});"
    "batchBtns.forEach(function(b){b.disabled=n===0;});"
    "if(!n)batchDets.forEach(function(d){d.removeAttribute('open');});"
    "}"
    "allCb.addEventListener('change',function(){checks.forEach(function(x){x.checked=allCb.checked;});syncSel();});"
    "checks.forEach(function(x){x.addEventListener('change',syncSel);});"
    "syncSel();"
    "});"
    "}"
    "if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',initBatchScopes);"
    "initBatchScopes();"
    "function renderTestBox(box,data){"
    "while(box.firstChild)box.removeChild(box.firstChild);"
    "box.hidden=false;"
    "if(!data||!data.ok){"
    "var errDiv=document.createElement('div');"
    "errDiv.className='rag-tester-error';"
    "var errs=(data&&data.validation_errors&&data.validation_errors.length)?data.validation_errors:['试测请求失败，请检查草稿语法或刷新重试'];"
    "errDiv.textContent='草稿校验未通过：'+errs.join('；');"
    "box.appendChild(errDiv);"
    "return;"
    "}"
    "var grid=document.createElement('div');"
    "grid.className='rag-tester-grid';"
    "var pairs=["
    "['分流分类',String(data.category||'-')],"
    "['命中原因',String(data.reason||'-')],"
    "['结案致谢 (is_closing_ack)',data.is_closing_ack?'是 (true)':'否 (false)'],"
    "['规范化文本',String(data.normalized_text||'(空)')]"
    "];"
    "for(var i=0;i<pairs.length;i++){"
    "var item=document.createElement('div');"
    "item.className='rag-tester-kv';"
    "var k=document.createElement('span');"
    "k.className='rag-tester-k';"
    "k.textContent=pairs[i][0];"
    "var v=document.createElement('code');"
    "v.className='rag-tester-v';"
    "v.textContent=pairs[i][1];"
    "item.appendChild(k);item.appendChild(v);grid.appendChild(item);"
    "}"
    "if(data.draft_applied){"
    "var note=document.createElement('p');"
    "note.className='rag-inline-meta';"
    "note.textContent='已实时应用当前编辑区未保存草稿（不写入磁盘或数据库）。';"
    "box.appendChild(note);"
    "}"
    "box.appendChild(grid);"
    "}"
    "document.addEventListener('submit',function(e){"
    "var form=e.target&&e.target.closest?e.target.closest('[data-filter-tester-form]'):null;"
    "if(!form||typeof fetch!=='function')return;"
    "e.preventDefault();"
    "var resultBox=form.parentElement?form.parentElement.querySelector('[data-filter-tester-result]'):null;"
    "if(!resultBox)return;"
    "var sampleInput=form.querySelector('[name=sample_text]');"
    "var sampleText=sampleInput?sampleInput.value:'';"
    "var msgTypeEl=form.querySelector('[name=msg_type]');"
    "var msgType=msgTypeEl?msgTypeEl.value:'text';"
    "var draftSrc=form.getAttribute('data-filter-draft-source');"
    "var draftMd='';"
    "if(draftSrc){var ta=document.getElementById(draftSrc);if(ta)draftMd=ta.value;}"
    "var params=new URLSearchParams();"
    "params.set('sample_text',sampleText);"
    "params.set('msg_type',msgType);"
    "if(draftMd)params.set('draft_markdown',draftMd);"
    "fetch(form.getAttribute('action')||'/dashboard/admin/rag/filters/test',{"
    "method:'POST',credentials:'same-origin',"
    "headers:{'Accept':'application/json','X-Requested-With':'fetch','Content-Type':'application/x-www-form-urlencoded'},"
    "body:params.toString()"
    "}).then(function(r){return r.json();}).then(function(data){"
    "renderTestBox(resultBox,data);"
    "}).catch(function(){"
    "renderTestBox(resultBox,{ok:false,validation_errors:['网络请求异常，请重试']});"
    "});"
    "});"
    "})();"
)

RAG_DOCS_EXTRA_CSS: str = """
/* ============================================================
   Admin RAG Document Library (.rag-*)
   Follows Reading Room OKLCH tokens from dashboard.css
   ============================================================ */
.rag-upload-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rag-upload-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.rag-file-input {
  flex: 1 1 280px;
  min-width: 0;
  max-width: 100%;
  padding: 9px 12px;
  border: 1px dashed var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface-tint);
  color: var(--ink);
  font-size: 13.5px;
}

.rag-file-input:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 2px;
}

.rag-upload-options {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
}

.rag-check-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13.5px;
  color: var(--ink);
  cursor: pointer;
}

.rag-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px 16px;
  margin: 16px 0 16px;
  border-bottom: 1px solid var(--rule-strong);
}

.rag-tabs {
  margin-bottom: 0;
  border-bottom: 0;
}

.rag-search-form {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-bottom: 6px;
}

.rag-search-input {
  width: 220px;
  padding: 6px 10px;
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}

.rag-search-input:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 1px;
}

.rag-doc-list {
  display: flex;
  flex-direction: column;
}

.rag-doc-row {
  display: flex;
  align-items: flex-start;
}

.rag-doc-row > .compact-item {
  flex: 1;
  min-width: 0;
}

.rag-row-checkbox {
  display: grid;
  place-items: center start;
  min-width: 28px;
  height: 36px;
  cursor: pointer;
}

.rag-doc-row .compact-item > summary::before {
  display: none;
}

.rag-doc-row .compact-item > summary {
  min-height: 36px;
  list-style: none;
}

.rag-doc-row .compact-item > summary > span {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  overflow-wrap: anywhere;
  white-space: normal;
}

.rag-doc-row summary .rag-inline-meta { white-space: normal; }

.rag-doc-row summary :is(.rag-tier-tag, .rag-dynamic-pill, .badge) {
  display: inline-flex;
  align-items: center;
  box-sizing: border-box;
  min-height: 22px;
  padding: 2px 7px;
  font-size: 12px;
  line-height: 16px;
  border-radius: 4px;
}

.rag-md-actions {
  display: flex;
  flex: none;
  gap: 4px;
}

.rag-md-actions > :is(a, button) {
  color: var(--ink);
}

.rag-doc-row .rag-md-actions > :is(a, button),
.rag-doc-row .rag-row-actions > :is(a, button),
.rag-doc-row .rag-row-actions details > summary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  min-width: 0;
  min-height: 0;
  box-shadow: none;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
}

.rag-doc-row .rag-md-actions > :is(a, button):hover,
.rag-doc-row .rag-row-actions > :is(a, button):hover,
.rag-doc-row .rag-row-actions details > summary:hover {
  background: var(--surface-tint);
}

.rag-row-actions > :is(a, button) > svg,
.rag-row-actions > details > summary > svg {
  width: 17px;
  height: 17px;
}

.rag-doc-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 6px 14px;
}

.rag-doc-title-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  flex: 1 1 0;
  min-width: 0;
}

.rag-doc-title {
  margin: 0;
  line-height: 32px;
  font-family: var(--font-sans);
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink);
  word-break: break-word;
}

.rag-file-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  background: var(--surface-tint);
  padding: 1px 6px;
  border-radius: 3px;
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rag-inline-meta {
  font-size: 12px;
  color: var(--muted);
  white-space: nowrap;
}

.rag-doc-title-group .rag-file-code,
.rag-doc-title-group .rag-inline-meta,
.rag-doc-title-group .rag-tab-count,
.rag-md-pane-bar .rag-inline-meta {
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
}

.rag-tier-tag {
  font-size: 11.5px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 3px;
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  color: var(--muted);
  white-space: nowrap;
}

.rag-tier-tag--tier2 {
  background: var(--green-soft);
  border-color: var(--green-border);
  color: var(--green);
}

.rag-tier-tag--preset {
  background: var(--teal-soft);
  border-color: var(--teal-border);
  color: var(--teal);
}

.rag-tier-tag--staged {
  background: var(--ochre-soft);
  border-color: var(--ochre-border);
  color: var(--ochre);
}

.rag-tier-tag--template {
  background: var(--green-soft);
  border-color: var(--green-border);
  color: var(--green-ink, var(--green));
}

.rag-tier-tag--filter {
  background: var(--ochre-soft);
  border-color: var(--ochre-border);
  color: var(--ochre-ink, var(--ochre));
}

.rag-tier-tag--prompt {
  background: var(--teal-soft);
  border-color: var(--teal-border);
  color: var(--teal);
}

.rag-tier-tag--policy {
  background: var(--green-soft);
  border-color: var(--green-border);
  color: var(--green-ink, var(--green));
}

.rag-panel-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.rag-pipeline-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.rag-layer-select {
  min-width: 0;
  max-width: min(420px, 100%);
  height: 36px;
  padding: 0 10px;
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}

.rag-inline-form {
  display: inline-flex;
  margin: 0;
}

.rag-preview-text {
  margin: 6px 0 2px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--body-ink);
  word-break: break-word;
}

.rag-load-warn {
  margin: 0 0 14px;
  padding: 11px 14px;
  border-radius: var(--radius-small);
  border: 1px solid var(--ochre-border);
  background: var(--ochre-soft);
  color: var(--ochre-ink, var(--ink));
  font-size: 13px;
  line-height: 1.55;
}

.rag-tester-box {
  margin-bottom: 14px;
  padding: 12px 14px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
}

.rag-tester-title {
  margin: 0 0 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink);
}

.rag-tester-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.rag-tester-input {
  flex: 1 1 280px;
  min-width: 180px;
  padding: 7px 10px;
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}

.rag-tester-result {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--rule);
}

.rag-tester-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 8px 12px;
  margin-top: 6px;
}

.rag-tester-kv {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 7px 10px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface);
}

.rag-tester-k {
  font-size: 11.5px;
  color: var(--muted);
}

.rag-tester-v {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  color: var(--ink);
  word-break: break-word;
}

.rag-tester-error {
  padding: 8px 10px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rust-border);
  background: var(--rust-soft);
  color: var(--rust);
  font-size: 12.5px;
}

.rag-editor-meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px 14px;
  margin-bottom: 12px;
}

.rag-editor-field {
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 100%;
  gap: 4px;
  font-size: 12.5px;
  font-weight: 550;
  color: var(--body-ink);
}

.rag-editor-field input,
.rag-editor-field select {
  min-height: 34px;
  padding: 5px 10px;
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-size: 13px;
}

.rag-regression-check {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  margin-top: 10px;
  font-size: 13px;
  font-weight: 550;
  color: var(--rust);
  cursor: pointer;
}

.rag-source-link {
  border-radius: 4px;
  color: var(--muted);
  text-decoration: none;
  vertical-align: middle;
  transition: color 0.15s var(--ease), background-color 0.15s var(--ease);
}

.rag-source-link:hover,
.rag-source-link:focus-visible {
  color: var(--green);
  background: var(--green-soft);
}

.rag-source-link:focus-visible {
  outline: 2px solid var(--green);
  outline-offset: 1px;
}

.rag-alias-row {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}

.rag-alias-chip {
  font-size: 11.5px;
  padding: 1px 7px;
  border-radius: 3px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  color: var(--body-ink);
}

.rag-chunk-grid {
  display: flex;
  flex-direction: column;
  margin-top: 10px;
  border-left: 2px solid var(--rule);
  padding-left: 14px;
}

.rag-chunk-item {
  padding: 10px 0;
  border-top: 1px solid var(--rule);
}

.rag-chunk-item:first-child {
  border-top: 0;
  padding-top: 2px;
}

.rag-chunk-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 12px;
  margin-bottom: 4px;
}

.rag-chunk-path {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
  font-family: var(--font-sans);
}

.rag-chunk-idx {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  margin-right: 6px;
}

.rag-chunk-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
  line-height: 1.65;
  color: var(--body-ink);
  font-family: var(--font-sans);
}

.rag-md-pre {
  margin: 10px 0 0;
  padding: 12px 14px;
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  border-radius: var(--radius-small);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--body-ink);
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
}

.rag-md-pane-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-top: 8px;
}

.rag-md-pane-bar + .rag-md-pre {
  margin-top: 8px;
}

.rag-editor-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-bottom: 12px;
}

.rag-editor-back {
  color: var(--green);
  font-size: 13px;
  font-weight: 600;
  text-decoration: none;
}

.rag-editor-back:hover {
  text-decoration: underline;
}

.rag-editor-textarea {
  width: 100%;
  min-height: 420px;
  padding: 14px 16px;
  border: 1px solid var(--rule-strong, var(--rule));
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--ink);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 13px;
  line-height: 1.65;
  resize: vertical;
  box-sizing: border-box;
}

.action-dialog:has(.rag-editor-textarea) {
  width: min(880px, calc(100% - 24px));
}

.action-dialog .rag-editor-textarea {
  min-height: min(420px, 45dvh);
  height: min(420px, 45dvh);
}

.rag-editor-textarea:focus {
  outline: 2px solid var(--green);
  outline-offset: 1px;
}

.rag-editor-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
}

.rag-val-box {
  margin: 0 0 14px;
  padding: 12px 16px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  font-size: 13px;
  line-height: 1.55;
}

.rag-val-box--ok {
  background: var(--green-soft);
  border-color: var(--green-border, var(--green));
  color: var(--green-ink, var(--green));
}

.rag-val-box--error {
  background: var(--rust-soft);
  border-color: var(--rust-border, var(--rust));
  color: var(--rust);
}

.rag-val-title {
  margin: 0 0 6px;
  font-size: 13.5px;
  font-weight: 600;
}

.rag-val-list {
  margin: 4px 0 0;
  padding-left: 18px;
}

.rag-val-list li {
  margin: 2px 0;
}

.rag-val-warn-block {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--rule);
  color: var(--ochre-ink, var(--muted));
}

.rag-row-actions {
  display: flex;
  align-items: flex-start;
  justify-content: flex-end;
  gap: 4px;
  flex: 0 0 auto;
  margin-left: auto;
  white-space: nowrap;
}

.rag-row-actions .action-dialog {
  white-space: normal;
  overflow-wrap: anywhere;
}

.rag-delete-confirm {
  display: inline-block;
  flex-shrink: 0;
}

.rag-delete-confirm > summary {
  list-style: none;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 28px;
  padding: 4px 10px;
  border: 1px solid var(--rust-border);
  border-radius: var(--radius-small);
  background: var(--surface);
  color: var(--rust);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.3;
  white-space: nowrap;
  user-select: none;
  transition: background-color 150ms var(--ease), border-color 150ms var(--ease);
}

.rag-delete-confirm > summary:hover,
.rag-delete-confirm > summary:focus-visible {
  background: var(--rust-soft);
  border-color: var(--rust);
}

.rag-delete-confirm > summary:focus-visible {
  outline: 2px solid var(--rust);
  outline-offset: 2px;
}

.rag-delete-confirm[open] > summary {
  background: var(--rust-soft);
  border-color: var(--rust);
}

.rag-delete-confirm > summary::-webkit-details-marker {
  display: none;
}

.rag-delete-confirm[open] {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  max-width: 100%;
}

.rag-delete-confirm[open] > form {
  min-width: 0;
}

.rag-delete-confirm[open] > form > .button {
  white-space: normal;
}

.rag-batch-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 6px 0 10px;
  border-bottom: 1px solid var(--rule);
  margin-bottom: 4px;
  font-size: 13px;
  color: var(--muted);
}

.rag-batch-bar .rag-check-label {
  margin: 0;
  padding: 0;
  gap: 8px;
}

.rag-batch-select-all,
.rag-batch-check,
#rag-staged-select-all,
.rag-staged-check {
  width: 15px;
  height: 15px;
  margin: 0;
  padding: 0;
  cursor: pointer;
  flex: 0 0 auto;
}

.rag-batch-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.rag-promote-menu {
  position: relative;
  display: inline-block;
}

.rag-promote-menu > summary {
  list-style: none;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--green);
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  user-select: none;
}

.rag-promote-menu > summary::-webkit-details-marker {
  display: none;
}

.rag-promote-menu[open] > summary {
  background: var(--green);
  color: var(--surface);
  border-color: var(--green);
}

.rag-promote-popover {
  position: absolute;
  right: 0;
  top: calc(100% + 4px);
  z-index: 30;
  min-width: 196px;
  background: var(--surface);
  border: 1px solid var(--rule-strong);
  border-radius: var(--radius-small);
  box-shadow: var(--shadow-md);
  padding: 6px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rag-promote-option {
  width: 100%;
  text-align: left;
  appearance: none;
  border: 0;
  background: transparent;
  padding: 6px 8px;
  border-radius: 4px;
  cursor: pointer;
  font-family: var(--font-sans);
  font-size: 12.5px;
  color: var(--ink);
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.rag-promote-option:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--green);
}

.rag-promote-option:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.rag-promote-option small {
  font-size: 11px;
  color: var(--muted);
}

.rag-pipeline-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 14px;
  padding: 10px 14px;
  margin-bottom: 14px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--rule);
  background: var(--surface);
  font-size: 13px;
  color: var(--body-ink);
}

.rag-pipeline-bar--running {
  border-color: var(--ochre-border);
  background: var(--ochre-soft);
  color: var(--ink);
}

.rag-pipeline-bar--failed {
  border-color: var(--rust-border);
  background: var(--rust-soft);
  color: var(--rust);
}

.rag-pipeline-bar--succeeded {
  border-color: var(--green-border);
  background: var(--green-soft);
}

.rag-dynamic-pill {
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 3px;
  border: 1px solid var(--green-border);
  background: var(--green-soft);
  color: var(--green);
  white-space: nowrap;
}

.rag-empty {
  padding: 20px 0;
  color: var(--muted);
  font-size: 13.5px;
}

@media (max-width: 960px) {
  .rag-search-input {
    width: 100%;
  }
}

@media (max-width: 720px) {
  .rag-doc-head {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 4px;
  }
  .rag-doc-title-group {
    display: contents;
  }
  .rag-doc-title-group > :not(.rag-doc-title) {
    grid-column: 1 / -1;
    justify-self: start;
  }
  .rag-row-actions {
    grid-area: 1 / 2;
    gap: 0;
  }
}
"""


@dataclass(frozen=True)
class RagChunkCard:
    """Single RAG chunk/card (either indexed in docstore.json or pure-Python preview)."""

    index: int
    node_id: str
    section_title: str
    header_path: str
    source_url: str
    text: str
    char_count: int
    from_live_index: bool


@dataclass(frozen=True)
class RagTier2Doc:
    """Tier 2 (`0.*.md`) source document paired with its indexed chunk cards."""

    file_name: str
    title: str
    source_url: str
    char_count: int
    byte_size: int
    updated_at: str
    raw_markdown: str
    chunks: tuple[RagChunkCard, ...]
    indexed: bool
    is_dynamic: bool = False
    parse_error: str = ""


@dataclass(frozen=True)
class RagPresetCard:
    """Tier 1 (`1.*.md`) fixed-answer preset card."""

    preset_id: str
    title: str
    aliases: tuple[str, ...]
    applicability: str
    source_kind: str  # "static" | "dynamic"
    file_name: str
    char_count: int
    body_text: str
    raw_markdown: str
    parse_error: str = ""


@dataclass(frozen=True)
class RagBackgroundDoc:
    """Background (`9.*.md`) reference document (excluded from vector retrieval)."""

    file_name: str
    title: str
    source_url: str
    char_count: int
    byte_size: int
    raw_markdown: str
    is_dynamic: bool = False
    parse_error: str = ""


@dataclass(frozen=True)
class RagStagedDoc:
    """List metadata for an uploaded or synced Markdown document."""

    file_name: str
    title: str
    source_url: str
    author: str
    published: str
    origin_source: str
    char_count: int | None
    byte_size: int
    empty_content: bool


@dataclass(frozen=True)
class RagDocumentInventory:
    """Snapshot of all RAG knowledge, template, filter, prompt, and policy asset layers."""

    tier2_docs: tuple[RagTier2Doc, ...]
    preset_cards: tuple[RagPresetCard, ...]
    background_docs: tuple[RagBackgroundDoc, ...]
    staged_docs: tuple[RagStagedDoc, ...]
    index_chunk_count: int
    index_ready: bool
    corpus_dir: str
    index_dir: str
    staged_dir: str
    template_cards: tuple[TemplateDocument, ...] = ()
    template_load_errors: tuple[TemplateLoadError, ...] = ()
    filter_cards: tuple[FilterRuleDocument, ...] = ()
    filter_load_errors: tuple[FilterLoadError, ...] = ()
    prompt_cards: tuple[PromptDocument, ...] = ()
    prompt_load_errors: tuple[PromptLoadError, ...] = ()
    policy_cards: tuple[PolicyDocument, ...] = ()
    policy_load_errors: tuple[PolicyLoadError, ...] = ()
    corpus_seeded: bool = False
    presets_seeded: bool = False
    templates_dir: str = ""
    filters_dir: str = ""
    prompts_dir: str = ""
    policies_dir: str = ""
    seed_filter_ids: frozenset[str] = frozenset()


_esc = escape_html


def _filter_supported_kwargs(fn: Any, candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Return only keyword arguments supported by `fn` (for cross-wave compatibility)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {k: v for k, v in candidates.items() if v is not None}
    return {k: v for k, v in candidates.items() if k in params and v is not None}


def _safe_http_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned
    return ""


def _format_mtime_utc8(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return ""


def _read_live_index_chunks(index_dir: Path | None) -> tuple[dict[str, list[RagChunkCard]], bool]:
    """Read real indexed chunk cards from LlamaIndex ``docstore.json`` without API calls."""
    if index_dir is None:
        return {}, False
    docstore_path = Path(index_dir) / "docstore.json"
    if not docstore_path.is_file():
        return {}, False
    try:
        raw = json.loads(docstore_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False
    nodes_map = raw.get("docstore/data") if isinstance(raw, dict) else None
    if not isinstance(nodes_map, dict):
        return {}, False

    grouped: dict[str, list[RagChunkCard]] = {}
    for node_id, entry in nodes_map.items():
        if not isinstance(entry, dict):
            continue
        inner = entry.get("__data__")
        if not isinstance(inner, dict):
            continue
        meta = inner.get("metadata") if isinstance(inner.get("metadata"), dict) else {}
        file_name = str(meta.get("file_name") or "").strip()
        text = str(inner.get("text") or "").strip()
        if not file_name and not text:
            continue
        bucket = grouped.setdefault(file_name, [])
        bucket.append(
            RagChunkCard(
                index=len(bucket) + 1,
                node_id=str(inner.get("id_") or node_id),
                section_title=str(meta.get("section_title") or meta.get("doc_title") or "正文").strip(),
                header_path=str(meta.get("header_path") or "/").strip(),
                source_url=str(meta.get("source") or "").strip(),
                text=text,
                char_count=len(text),
                from_live_index=True,
            )
        )
    return grouped, True


def _preview_chunks_for_markdown(
    body: str,
    *,
    doc_title: str,
    file_name: str,
    source_url: str,
) -> tuple[RagChunkCard, ...]:
    if not body.strip():
        return ()
    previews = _chunk_sections_pure_python(
        body,
        doc_title=doc_title or Path(file_name).stem,
        file_name=file_name,
        source_url=source_url,
    )
    return tuple(
        RagChunkCard(
            index=idx + 1,
            node_id=f"preview-{idx + 1}",
            section_title=item.section_title,
            header_path=item.header_path,
            source_url=item.source_url,
            text=item.text,
            char_count=len(item.text),
            from_live_index=False,
        )
        for idx, item in enumerate(previews)
    )


def _describe_file_parse_error(exc: BaseException) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return "非 UTF-8 编码，无法读取"
    if _yaml is not None and isinstance(exc, _yaml.YAMLError):
        return "YAML Frontmatter 解析失败"
    if isinstance(exc, ValueError):
        return "文档格式异常"
    return "文件读取失败"


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _has_real_staged_body(body: str, title: str) -> bool:
    """Return True if ``body`` has meaningful content beyond a bare ``# <title>`` heading."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return False
    if len(lines) == 1 and lines[0].startswith("# "):
        heading_text = lines[0][2:].strip()
        if title and heading_text == title.strip():
            return False
    return True


def _clear_empty_content_frontmatter(markdown_text: str, *, title: str) -> tuple[str, bool]:
    """Rewrite ``empty_content: true`` to ``false`` in frontmatter when real body text exists."""
    fm_match = FRONTMATTER_RE.match(markdown_text)
    if fm_match is None:
        return markdown_text, False
    raw_yaml = fm_match.group(1) or ""
    body = markdown_text[fm_match.end() :]
    if not _has_real_staged_body(body.strip(), title):
        return markdown_text, False

    parsed: object
    if _yaml is not None:
        try:
            parsed = _yaml.safe_load(raw_yaml)
        except _yaml.YAMLError:
            return markdown_text, False
    else:
        parsed = _fallback_parse_yaml_mapping(raw_yaml)
    if not isinstance(parsed, dict):
        return markdown_text, False
    raw_flag = parsed.get("empty_content")
    is_marked_empty = raw_flag is True or (
        isinstance(raw_flag, str) and raw_flag.strip().lower() in {"true", "yes", "on"}
    )
    if not is_marked_empty:
        return markdown_text, False

    replaced_yaml, count = _FM_EMPTY_CONTENT_TRUE_RE.subn(r"\g<1>false\g<2>", raw_yaml, count=1)
    used_yaml = replaced_yaml
    if count == 0:
        if _yaml is not None:
            updated_meta = dict(parsed)
            updated_meta["empty_content"] = False
            used_yaml = _yaml.safe_dump(
                updated_meta,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ).strip()
        else:
            return markdown_text, False
    elif _yaml is not None:
        try:
            verify = _yaml.safe_load(replaced_yaml)
        except _yaml.YAMLError:
            verify = None
        if not isinstance(verify, dict) or verify.get("empty_content") is not False:
            updated_meta = dict(parsed)
            updated_meta["empty_content"] = False
            used_yaml = _yaml.safe_dump(
                updated_meta,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ).strip()

    header_prefix = markdown_text[: fm_match.start(1)]
    header_suffix = markdown_text[fm_match.end(1) : fm_match.end()]
    return f"{header_prefix}{used_yaml}{header_suffix}{body}", True


def _preset_doc_to_card(preset: PresetDocument) -> RagPresetCard:
    preset_path = Path(preset.source_path) if getattr(preset, "source_path", None) else None
    raw_text = ""
    if preset_path is not None and preset_path.is_file():
        try:
            raw_text = preset_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw_text = preset.body
    else:
        raw_text = preset.body
    is_dynamic = bool(getattr(preset, "is_dynamic", False))
    return RagPresetCard(
        preset_id=preset.preset_id,
        title=preset.title,
        aliases=tuple(preset.aliases),
        applicability=preset.applicability,
        source_kind="dynamic" if is_dynamic else "static",
        file_name=preset_path.name if preset_path is not None else f"1. {preset.title}.md",
        char_count=len(preset.body.strip()),
        body_text=preset.body,
        raw_markdown=raw_text,
    )


def _load_presets_safely(
    corpus_path: Path | None,
    dynamic_presets_dir: Path | None,
) -> tuple[PresetCatalog, list[RagPresetCard]]:
    """Load `1.*.md` presets without letting one malformed or non-UTF-8 file crash the page."""
    try:
        catalog = PresetCatalog.from_corpus_dirs(corpus_path, dynamic_presets_dir)
        return catalog, [_preset_doc_to_card(preset) for preset in catalog.presets]
    except _FILE_PARSE_ERRORS as exc:
        _LOGGER.warning("Falling back to per-file preset scan due to parse error: %s", exc)

    error_cards: list[RagPresetCard] = []

    def _scan_dir(directory: Path | None, *, is_dynamic: bool) -> list[PresetDocument]:
        if directory is None or not Path(directory).is_dir():
            return []
        docs: list[PresetDocument] = []
        seen_ids: set[str] = set()
        for md_path in sorted(Path(directory).glob("1.*.md")):
            raw = ""
            try:
                raw = md_path.read_text(encoding="utf-8")
                meta, body = split_frontmatter(raw)
                if not body:
                    continue
                preset_id = _extract_preset_id(meta, md_path)
                if preset_id in seen_ids:
                    raise ValueError(f"Duplicate preset id: {preset_id}")
                seen_ids.add(preset_id)
                title = (
                    str(meta.get("title")).strip()
                    if isinstance(meta.get("title"), str) and str(meta.get("title")).strip()
                    else md_path.stem.removeprefix("1.").strip()
                )
                raw_aliases = meta.get("aliases") or []
                aliases = (
                    tuple(
                        str(item).strip()
                        for item in raw_aliases
                        if isinstance(item, (str, int, float)) and str(item).strip()
                    )
                    if isinstance(raw_aliases, list)
                    else ()
                )
                applicability = (
                    str(meta.get("applicability")).strip()
                    if isinstance(meta.get("applicability"), str)
                    else ""
                )
                docs.append(
                    PresetDocument(
                        preset_id=preset_id,
                        title=title,
                        aliases=aliases,
                        applicability=applicability,
                        body=body,
                        source_path=md_path,
                        is_dynamic=is_dynamic,
                    )
                )
            except _FILE_PARSE_ERRORS as file_exc:
                _LOGGER.warning("Skipping corrupt preset file %s: %s", md_path, file_exc)
                error_cards.append(
                    RagPresetCard(
                        preset_id=md_path.stem,
                        title=md_path.stem.removeprefix("1.").strip() or md_path.stem,
                        aliases=(),
                        applicability="",
                        source_kind="dynamic" if is_dynamic else "static",
                        file_name=md_path.name,
                        char_count=0,
                        body_text="",
                        raw_markdown=raw,
                        parse_error=_describe_file_parse_error(file_exc),
                    )
                )
        return docs

    static_docs = _scan_dir(corpus_path, is_dynamic=False)
    dynamic_docs = _scan_dir(dynamic_presets_dir, is_dynamic=True)
    dynamic_by_id = {doc.preset_id: doc for doc in dynamic_docs}
    merged: list[PresetDocument] = []
    replaced_ids: set[str] = set()
    for doc in static_docs:
        override = dynamic_by_id.get(doc.preset_id)
        if override is not None:
            merged.append(override)
            replaced_ids.add(doc.preset_id)
        else:
            merged.append(doc)
    for doc in dynamic_docs:
        if doc.preset_id not in replaced_ids:
            merged.append(doc)

    accepted_docs: list[PresetDocument] = []
    seen_norm_aliases: set[str] = set()
    for doc in merged:
        doc_norms = {normalize_alias_text(a) for a in doc.aliases if normalize_alias_text(a)}
        if doc_norms & seen_norm_aliases:
            error_cards.append(
                dataclass_replace(
                    _preset_doc_to_card(doc),
                    parse_error="触发别名与其他卡片冲突",
                )
            )
            continue
        seen_norm_aliases.update(doc_norms)
        accepted_docs.append(doc)

    catalog = PresetCatalog(accepted_docs)
    return catalog, [_preset_doc_to_card(preset) for preset in catalog.presets] + error_cards


def load_rag_document_inventory(
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    index_dir: Path | None = None,
    staged_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    seed_assets_dir: Path | None = None,
) -> RagDocumentInventory:
    """Load read-only snapshots of all knowledge, template, filter, prompt, and policy asset layers."""
    corpus_path = Path(corpus_dir)
    live_chunks_by_file, index_ready = _read_live_index_chunks(index_dir)

    eff_corpus_dir, eff_dynamic_corpus_dir = resolve_active_corpus_dirs(
        corpus_path,
        dynamic_corpus_dir,
    )
    corpus_seeded = dynamic_corpus_dir is not None and eff_dynamic_corpus_dir is None

    merged_corpus_files: dict[str, tuple[Path, bool]] = {}
    if eff_corpus_dir.is_dir():
        for path in sorted(eff_corpus_dir.iterdir()):
            if not path.is_symlink() and path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                merged_corpus_files[path.name] = (path, corpus_seeded)
    if eff_dynamic_corpus_dir is not None:
        dyn_corpus_path = Path(eff_dynamic_corpus_dir)
        if dyn_corpus_path.is_dir():
            for path in sorted(dyn_corpus_path.iterdir()):
                if not path.is_symlink() and path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                    merged_corpus_files[path.name] = (path, True)

    tier2_docs: list[RagTier2Doc] = []
    background_docs: list[RagBackgroundDoc] = []
    for file_name in sorted(merged_corpus_files):
        path, is_dynamic = merged_corpus_files[file_name]
        if not (path.name.startswith("0.") or path.name.startswith("9.")):
            continue
        raw_text = ""
        byte_size = 0
        fm: dict[str, Any] = {}
        body = ""
        parse_error = ""
        try:
            byte_size = path.stat().st_size
            raw_text = path.read_text(encoding="utf-8")
            fm, body = split_frontmatter(raw_text)
        except _FILE_PARSE_ERRORS as exc:
            _LOGGER.warning("Failed to parse corpus file %s: %s", path, exc)
            parse_error = _describe_file_parse_error(exc)
        title = str(fm.get("title") or path.stem).strip()
        source_url = str(fm.get("source") or "").strip()

        if path.name.startswith("0."):
            live_chunks = live_chunks_by_file.get(path.name)
            if live_chunks:
                chunks = tuple(live_chunks)
                indexed = True
            elif parse_error:
                chunks = ()
                indexed = False
            else:
                try:
                    chunks = _preview_chunks_for_markdown(
                        body,
                        doc_title=title,
                        file_name=path.name,
                        source_url=source_url,
                    )
                except ValueError as exc:
                    _LOGGER.warning("Failed to preview chunks for %s: %s", path, exc)
                    chunks = ()
                    parse_error = _describe_file_parse_error(exc)
                indexed = False
            tier2_docs.append(
                RagTier2Doc(
                    file_name=path.name,
                    title=title,
                    source_url=source_url,
                    char_count=len(body.strip()),
                    byte_size=byte_size,
                    updated_at=_format_mtime_utc8(path),
                    raw_markdown=raw_text,
                    chunks=chunks,
                    indexed=indexed,
                    is_dynamic=is_dynamic,
                    parse_error=parse_error,
                )
            )
        elif path.name.startswith("9."):
            background_docs.append(
                RagBackgroundDoc(
                    file_name=path.name,
                    title=title,
                    source_url=source_url,
                    char_count=len(body.strip()),
                    byte_size=byte_size,
                    raw_markdown=raw_text,
                    is_dynamic=is_dynamic,
                    parse_error=parse_error,
                )
            )

    eff_static_presets_dir, eff_dynamic_presets_dir = resolve_active_presets_dirs(
        corpus_path,
        dynamic_presets_dir,
    )
    presets_seeded = eff_static_presets_dir is None
    _, preset_cards = _load_presets_safely(eff_static_presets_dir, eff_dynamic_presets_dir)

    template_catalog = TemplateCatalog.from_dir(templates_dir)
    filter_catalog = FilterRuleCatalog.from_dir(filters_dir)
    prompt_catalog = PromptCatalog.from_dir(prompts_dir)
    policy_catalog = PolicyCatalog.from_dir(policies_dir)

    seed_filter_ids: frozenset[str]
    if seed_assets_dir is not None and (Path(seed_assets_dir) / "filters").is_dir():
        seed_cat = FilterRuleCatalog.from_dir(Path(seed_assets_dir) / "filters")
        seed_filter_ids = frozenset(doc.rule_id for doc in seed_cat.rules)
    else:
        seed_filter_ids = REQUIRED_SYSTEM_FILTER_RULE_IDS

    staged_docs: list[RagStagedDoc] = []
    if staged_dir is not None and Path(staged_dir).is_dir():
        staged_path = Path(staged_dir)
        manifest_by_file: dict[str, dict[str, Any]] = {}
        manifest_path = staged_path / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                articles_map = manifest_raw.get("articles") if isinstance(manifest_raw, dict) else None
                if isinstance(articles_map, dict):
                    for entry in articles_map.values():
                        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
                            continue
                        entry_state = str(entry.get("state") or MANIFEST_STATE_STAGED).strip().lower()
                        if entry_state in _TOMBSTONE_STATES:
                            continue
                        manifest_by_file[entry["filename"]] = entry
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                _LOGGER.warning("Could not read staged manifest at %s: %s", manifest_path, exc)

        def staged_sort_key(entry: tuple[str, os.stat_result]) -> tuple[str, float]:
            name, info = entry
            meta = manifest_by_file.get(name, {})
            return str(meta.get("published") or meta.get("update_time") or ""), info.st_mtime

        for name, info in sorted(_staged_markdown_stats(staged_path), key=staged_sort_key, reverse=True):
            meta = manifest_by_file.get(name, {})
            published = str(meta.get("published") or meta.get("update_time") or "").strip()
            if not published:
                published = datetime.fromtimestamp(info.st_mtime, tz=UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")
            elif len(published) > 16 and "T" in published:
                published = published[:10]
            staged_docs.append(
                RagStagedDoc(
                    file_name=name,
                    title=str(meta.get("title") or Path(name).stem).strip(),
                    source_url=str(meta.get("source") or "").strip(),
                    author=str(meta.get("author") or "").strip(),
                    published=published,
                    origin_source=str(meta.get("origin_source") or "local_file").strip(),
                    char_count=_coerce_int(meta.get("char_count")) if "char_count" in meta else None,
                    byte_size=info.st_size,
                    empty_content=not info.st_size or bool(meta.get("empty_content")),
                )
            )

    index_chunk_count = sum(len(chunks) for chunks in live_chunks_by_file.values())
    return RagDocumentInventory(
        tier2_docs=tuple(tier2_docs),
        preset_cards=tuple(preset_cards),
        background_docs=tuple(background_docs),
        staged_docs=tuple(staged_docs),
        index_chunk_count=index_chunk_count,
        index_ready=index_ready,
        corpus_dir=str(eff_corpus_dir if corpus_seeded else corpus_path),
        index_dir=str(index_dir) if index_dir is not None else "",
        staged_dir=str(staged_dir) if staged_dir is not None else "",
        template_cards=template_catalog.templates,
        template_load_errors=template_catalog.load_errors,
        filter_cards=filter_catalog.rules,
        filter_load_errors=filter_catalog.load_errors,
        prompt_cards=prompt_catalog.prompts,
        prompt_load_errors=prompt_catalog.load_errors,
        policy_cards=policy_catalog.policies,
        policy_load_errors=policy_catalog.load_errors,
        corpus_seeded=corpus_seeded,
        presets_seeded=presets_seeded,
        templates_dir=str(templates_dir) if templates_dir is not None else "",
        filters_dir=str(filters_dir) if filters_dir is not None else "",
        prompts_dir=str(prompts_dir) if prompts_dir is not None else "",
        policies_dir=str(policies_dir) if policies_dir is not None else "",
        seed_filter_ids=seed_filter_ids,
    )


def _safe_raw_upload_filename(original_name: str, content_sha256: str) -> str:
    stem = Path(original_name).stem
    slug = _SAFE_SLUG_STRIP_RE.sub("-", stem).strip("-_")
    slug = _COLLAPSE_DASH_RE.sub("-", slug)[:48].rstrip("-_") or "uploaded"
    date_prefix = datetime.now(UTC_PLUS_8).strftime("%Y-%m-%d")
    return f"{date_prefix}_{content_sha256[:8]}_{slug}.md"


def save_uploaded_markdown_files(
    staged_dir: Path,
    uploads: Sequence[tuple[str, bytes]],
    *,
    clean_obsidian: bool = True,
    policy_catalog: PolicyCatalog | None = None,
    reject_duplicate_targets: bool = False,
) -> dict[str, Any]:
    """Validate, optionally clean, and atomically save uploaded `.md` files into staging."""
    if not uploads:
        return {"saved": 0, "skipped": 0, "errors": ["未选择任何 .md 文件"]}
    if len(uploads) > MAX_UPLOAD_BATCH_FILES:
        return {
            "saved": 0,
            "skipped": len(uploads),
            "errors": [f"单次最多上传 {MAX_UPLOAD_BATCH_FILES} 个文件"],
        }

    root = Path(staged_dir)
    root.mkdir(parents=True, exist_ok=True)

    now_iso = datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")
    skipped = 0
    errors: list[str] = []
    prepared: list[tuple[str, str, str, str, dict[str, Any]]] = []

    for raw_name, raw_bytes in uploads:
        safe_base = Path(str(raw_name or "")).name
        suffix = Path(safe_base).suffix.lower()
        if suffix not in {".md", ".markdown"}:
            skipped += 1
            errors.append(f"已跳过非 Markdown 文件：{safe_base or '(未命名)'}")
            continue
        if not raw_bytes or not raw_bytes.strip():
            skipped += 1
            errors.append(f"已跳过空文件：{safe_base}")
            continue
        if len(raw_bytes) > MAX_UPLOAD_FILE_BYTES:
            skipped += 1
            errors.append(f"文件超过 512 KiB 上限：{safe_base}")
            continue
        try:
            decoded = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            skipped += 1
            errors.append(f"文件不是有效的 UTF-8 编码：{safe_base}")
            continue

        if clean_obsidian:
            cleaner_kwargs = _filter_supported_kwargs(
                clean_obsidian_clipper_markdown,
                {"policy_catalog": policy_catalog},
            )
            cleaned = clean_obsidian_clipper_markdown(
                decoded,
                fallback_title=Path(safe_base).stem,
                **cleaner_kwargs,
            )
            legacy_filename = safe_obsidian_output_filename(cleaned)
            filename = safe_obsidian_output_filename(cleaned, include_content_hash=True)
            doc_key = f"obsidian_clipper:{filename}"
            entry = {
                "doc_key": doc_key,
                "title": cleaned.title,
                "source": cleaned.source,
                "author": cleaned.author,
                "published": cleaned.published,
                "origin_source": "obsidian_clipper",
                "content_sha256": cleaned.content_sha256,
                "empty_content": cleaned.empty_content,
                "char_count": len(cleaned.body_markdown),
                "filename": filename,
                "fetched_at": now_iso,
                "state": MANIFEST_STATE_STAGED,
            }
            prepared.append((filename, legacy_filename, cleaned.markdown_text, doc_key, entry))
        else:
            try:
                fm, body = split_frontmatter(decoded)
            except _FILE_PARSE_ERRORS as exc:
                _LOGGER.warning("Malformed frontmatter in raw upload %s: %s", safe_base, exc)
                fm, body = {}, decoded
            content_sha256 = hashlib.sha256(decoded.encode("utf-8")).hexdigest()
            filename = _safe_raw_upload_filename(safe_base, content_sha256)
            final_text = decoded if decoded.endswith("\n") else (decoded + "\n")
            title = str(fm.get("title") or Path(safe_base).stem).strip()
            source = _normalize_article_url(fm.get("source"))
            published = str(fm.get("published") or fm.get("created") or "").strip()
            doc_key = f"manual_upload:{filename}"
            entry = {
                "doc_key": doc_key,
                "title": title,
                "source": source,
                "author": str(fm.get("author") or "").strip(),
                "published": published,
                "origin_source": "manual_upload",
                "content_sha256": content_sha256,
                "empty_content": not bool(body.strip()),
                "char_count": len(body.strip()),
                "filename": filename,
                "fetched_at": now_iso,
                "state": MANIFEST_STATE_STAGED,
            }
            prepared.append((filename, "", final_text, doc_key, entry))

    saved_files: list[str] = []
    archive_full = False
    if prepared:
        store = ArticleArchiveStore(root)
        with store.locked(), ExitStack() as rollback:
            manifest = store.load_manifest()
            targets: list[tuple[str, str, str, dict[str, Any]]] = []
            for filename, legacy_filename, final_text, doc_key, entry in prepared:
                target_filename = filename
                target_doc_key = doc_key
                target_entry = entry
                if legacy_filename and doc_key not in manifest:
                    legacy_doc_key = f"obsidian_clipper:{legacy_filename}"
                    legacy_entry = manifest.get(legacy_doc_key)
                    if legacy_entry is not None:
                        digest = str(entry["content_sha256"])
                        matches_legacy = str(legacy_entry.get("content_sha256") or "") == digest
                        legacy_path = root / legacy_filename
                        if not matches_legacy and legacy_path.is_file():
                            try:
                                legacy_text = legacy_path.read_text(encoding="utf-8")
                                legacy_frontmatter, _ = split_frontmatter(legacy_text)
                            except _FILE_PARSE_ERRORS:
                                pass
                            else:
                                matches_legacy = str(legacy_frontmatter.get("content_sha256") or "") == digest
                        if matches_legacy:
                            target_filename = legacy_filename
                            target_doc_key = legacy_doc_key
                            target_entry = {**entry, "doc_key": legacy_doc_key, "filename": legacy_filename}
                targets.append((target_filename, final_text, target_doc_key, target_entry))

            target_texts: dict[str, str] = {}
            conflicting_content = False
            for filename, final_text, _, _ in targets:
                if filename in target_texts and target_texts[filename] != final_text:
                    conflicting_content = True
                target_texts[filename] = final_text
            if conflicting_content or (reject_duplicate_targets and len(target_texts) != len(targets)):
                return {
                    "saved": 0,
                    "skipped": skipped + len(prepared),
                    "conflict": True,
                    "errors": errors,
                }

            budget = _StagedArchiveBudget(root)
            new_entries: dict[str, dict[str, Any]] = {}
            seen_targets: set[str] = set()
            backups: list[Path] = []
            for filename, final_text, doc_key, entry in targets:
                if filename in seen_targets:
                    skipped += 1
                    continue
                seen_targets.add(filename)
                if not budget.reserve(filename, len(final_text.encode("utf-8"))):
                    archive_full = True
                    skipped += 1
                    continue
                target = root / filename
                if target.exists() or target.is_symlink():
                    backup = _backup_archive_file(target)
                    backups.append(backup)
                    rollback.callback(_restore_archive_file, backup, target)
                else:
                    rollback.callback(_remove_archive_file, target)
                atomic_write_text(target, final_text, mode=0o600)
                new_entries[doc_key] = entry
                saved_files.append(filename)
            store.upsert_staged_entries(new_entries)
            rollback.pop_all()
            for backup in backups:
                _remove_archive_file(backup)

    if archive_full:
        errors.append(_STAGED_ARCHIVE_FULL)
    return {
        "saved": len(saved_files),
        "skipped": skipped,
        "files": saved_files,
        "errors": errors,
        "archive_full": archive_full,
    }


def delete_staged_markdown_files(
    staged_dir: Path,
    filenames: Sequence[str],
    *,
    state: str = MANIFEST_STATE_DELETED,
) -> int:
    """Safely delete staged `.md` files and write manifest tombstones under archive lock."""
    root = Path(staged_dir).resolve()
    if not root.is_dir():
        return 0

    store = ArticleArchiveStore(root)
    backups: dict[str, Path] = {}
    with store.locked():
        store.load_manifest()
        try:
            for raw_name in filenames:
                clean_name = str(raw_name or "").strip()
                if (
                    not clean_name
                    or clean_name in backups
                    or "/" in clean_name
                    or "\\" in clean_name
                    or ".." in clean_name
                    or clean_name.startswith(".")
                    or not clean_name.lower().endswith(".md")
                ):
                    continue
                target = root / clean_name
                try:
                    if not stat.S_ISREG(target.lstat().st_mode):
                        continue
                    # Keep each original recoverable until the manifest write succeeds.
                    backups[clean_name] = target.rename(root / f".staged-delete-{uuid4().hex}.bak")
                except OSError:
                    continue

            if backups:
                store.mark_files_state(list(backups), state=state)
        except BaseException:
            for name, backup in backups.items():
                _restore_archive_file(backup, root / name)
            raise

        for backup in backups.values():
            _remove_archive_file(backup)
    return len(backups)


def mark_staged_files_promoted(staged_dir: Path, filenames: Sequence[str]) -> int:
    """Safely remove promoted staged `.md` files and record ``promoted`` tombstones under lock."""
    return delete_staged_markdown_files(staged_dir, filenames, state=MANIFEST_STATE_PROMOTED)


def delete_staged_markdown_file(staged_dir: Path, filename: str) -> bool:
    """Safely delete a single `.md` file inside `staged_dir` and write its manifest tombstone."""
    return delete_staged_markdown_files(staged_dir, (filename,)) > 0


@dataclass(frozen=True)
class StagedMarkdownValidation:
    """Deterministic format validation result for an edited staged Markdown document."""

    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    title: str
    source: str
    author: str
    published: str
    char_count: int
    byte_size: int
    preview_chunks: tuple[RagChunkCard, ...]
    normalized_markdown: str


def _resolve_staged_file(staged_dir: Path, filename: str) -> Path | None:
    root = Path(staged_dir).resolve()
    if not root.is_dir():
        return None
    clean_name = str(filename or "").strip()
    if (
        not clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
        or clean_name.startswith(".")
        or not clean_name.lower().endswith(".md")
    ):
        return None
    target = root / clean_name
    if target.is_symlink() or not target.is_file():
        return None
    return target


class MarkdownEditConflictError(ValueError):
    """The saved document no longer matches the editor's snapshot."""


def markdown_edit_revision(content: str, *, is_dynamic: bool = False) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"dynamic:{digest}" if is_dynamic else digest


def _read_editor_markdown(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()


def read_staged_markdown_file(staged_dir: Path, filename: str) -> tuple[str, str] | None:
    """Safely read a single staged `.md` file inside `staged_dir`."""
    target = _resolve_staged_file(staged_dir, filename)
    if target is None:
        return None
    try:
        content = _read_editor_markdown(target)
    except (OSError, UnicodeDecodeError):
        return None
    return target.name, content


def _stringify_meta_scalar(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(_stringify_meta_scalar(item) for item in value if _stringify_meta_scalar(item))
    return str(value).strip()


def validate_staged_markdown(raw_markdown: str, *, filename: str = "") -> StagedMarkdownValidation:
    """Validate YAML frontmatter, Markdown syntax, size limits, and RAG chunkability."""
    normalized = str(raw_markdown or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    errors: list[str] = []
    warnings: list[str] = []

    if "\x00" in normalized:
        errors.append("文档包含非法空字符（NUL）。")
    if not normalized.strip():
        errors.append("文档内容不能为空。")

    encoded_bytes = normalized.encode("utf-8")
    byte_size = len(encoded_bytes)
    if byte_size > MAX_UPLOAD_FILE_BYTES:
        errors.append(f"文档超过 512 KiB 大小上限（当前 {byte_size:,} 字节）。")

    meta: dict[str, object] = {}
    body = ""
    title = ""
    source = ""
    author = ""
    published = ""

    if normalized.strip():
        first_line = normalized.split("\n", 1)[0].strip()
        if first_line != "---":
            errors.append("缺少 YAML Frontmatter 头部（文档首行须以 --- 开头并包含 title 字段）。")
            body = normalized.strip()
        else:
            fm_match = FRONTMATTER_RE.match(normalized)
            if fm_match is None:
                errors.append("YAML Frontmatter 缺少结束分隔线 ---。")
                body = ""
            else:
                raw_yaml = fm_match.group(1) or ""
                body = normalized[fm_match.end() :].strip()
                parsed_yaml: object = None
                yaml_ok = True
                if _yaml is not None:
                    try:
                        parsed_yaml = _yaml.safe_load(raw_yaml)
                    except _yaml.YAMLError as exc:
                        yaml_ok = False
                        mark = getattr(exc, "problem_mark", None)
                        if mark is not None:
                            errors.append(
                                f"YAML Frontmatter 语法错误（第 {mark.line + 2} 行第 {mark.column + 1} 列）。"
                            )
                        else:
                            errors.append("YAML Frontmatter 语法错误，请检查键值与缩进格式。")
                else:
                    parsed_yaml = _fallback_parse_yaml_mapping(raw_yaml)

                if yaml_ok:
                    if not isinstance(parsed_yaml, dict):
                        errors.append("YAML Frontmatter 必须是键值对映射（key: value）。")
                    else:
                        meta = parsed_yaml
                        title = _stringify_meta_scalar(meta.get("title"))
                        if not title:
                            errors.append("YAML Frontmatter 缺少非空的 title 字段。")
                        raw_source = _stringify_meta_scalar(meta.get("source"))
                        if raw_source:
                            safe_src = _safe_http_url(raw_source)
                            if not safe_src:
                                errors.append("Frontmatter 中的 source 字段不是合法的 http/https 链接。")
                            else:
                                source = safe_src
                        else:
                            warnings.append("未配置 source 原文链接（如需在问答引用中附带原文链接建议补充）。")

                        raw_aliases = meta.get("aliases")
                        if raw_aliases is not None:
                            if not isinstance(raw_aliases, list) or not all(
                                isinstance(item, (str, int, float)) and str(item).strip()
                                for item in raw_aliases
                            ):
                                errors.append("Frontmatter 中的 aliases 字段必须是非空字符串列表。")

                        author = _stringify_meta_scalar(meta.get("author"))
                        published = _stringify_meta_scalar(meta.get("published") or meta.get("created"))

    if normalized.strip() and not body:
        errors.append("Markdown 正文为空，请补充有效文本内容后再保存。")

    if body:
        open_fence_char = ""
        open_fence_len = 0
        open_fence_line = 0
        heading_no_space_lines: list[int] = []
        image_count = 0

        for idx, line in enumerate(body.splitlines(), start=1):
            fence_match = _FENCE_LINE_RE.match(line)
            if fence_match is not None:
                marker = fence_match.group(1)
                rest = fence_match.group(2).strip()
                if not open_fence_char:
                    open_fence_char = marker[0]
                    open_fence_len = len(marker)
                    open_fence_line = idx
                    continue
                if marker[0] == open_fence_char and len(marker) >= open_fence_len and not rest:
                    open_fence_char = ""
                    open_fence_len = 0
                    open_fence_line = 0
                    continue
            if open_fence_char:
                continue

            if _HEADING_NO_SPACE_RE.match(line):
                heading_no_space_lines.append(idx)
            image_count += len(_INLINE_MD_IMAGE_RE.findall(line))

        if open_fence_char:
            errors.append(
                f"正文第 {open_fence_line} 行开始的代码块围栏（{open_fence_char * open_fence_len}）未闭合。"
            )
        if heading_no_space_lines:
            shown = "、".join(str(n) for n in heading_no_space_lines[:3])
            suffix = " 等" if len(heading_no_space_lines) > 3 else ""
            warnings.append(
                f"正文第 {shown}{suffix} 行标题符号“#”后缺少空格，可能无法识别为标准 Markdown 标题。"
            )
        if image_count > 0:
            warnings.append(
                f"正文包含 {image_count} 处 Markdown 图片语法，纯文本 RAG 检索不会读取图片内容。"
            )
        if len(body) > 300 and not re.search(r"^#{1,3}\s+\S", body, re.MULTILINE):
            warnings.append("正文超过 300 字但未包含 Markdown 标题（如 ## 章节名），可能影响分块粒度。")

    preview_chunks: tuple[RagChunkCard, ...] = ()
    if body:
        try:
            preview_chunks = _preview_chunks_for_markdown(
                body,
                doc_title=title or Path(filename or "staged.md").stem,
                file_name=filename or "staged.md",
                source_url=source,
            )
        except Exception:
            errors.append("RAG 模拟切块失败，请检查 Markdown 结构。")
        else:
            if not preview_chunks:
                errors.append("未能生成有效的 RAG 模拟切块，请检查正文结构。")

    final_markdown = normalized if normalized.endswith("\n") else (normalized + "\n")
    return StagedMarkdownValidation(
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        title=title,
        source=source,
        author=author,
        published=published,
        char_count=len(body),
        byte_size=len(final_markdown.encode("utf-8")),
        preview_chunks=preview_chunks,
        normalized_markdown=final_markdown,
    )


def save_edited_staged_markdown_file(
    staged_dir: Path,
    filename: str,
    raw_markdown: str,
    *,
    expected_revision: str | None = None,
) -> tuple[bool, StagedMarkdownValidation | None]:
    """Validate format strictly first, then atomically save and mark edited under archive lock."""
    target = _resolve_staged_file(staged_dir, filename)
    if target is None:
        return False, None

    validation = validate_staged_markdown(raw_markdown, filename=target.name)
    if not validation.ok:
        return False, validation

    final_markdown, fm_updated = _clear_empty_content_frontmatter(
        validation.normalized_markdown,
        title=validation.title,
    )
    if fm_updated:
        validation = dataclass_replace(
            validation,
            normalized_markdown=final_markdown,
            byte_size=len(final_markdown.encode("utf-8")),
        )

    fm_after, body_after = split_frontmatter(final_markdown)
    has_real_body = _has_real_staged_body(body_after, validation.title)
    is_empty = not has_real_body and bool(fm_after.get("empty_content", not bool(body_after.strip())))
    root = Path(staged_dir).resolve()
    store = ArticleArchiveStore(root)
    with store.locked():
        manifest = store.load_manifest()
        locked_target = _resolve_staged_file(staged_dir, target.name)
        if locked_target is None:
            return False, None
        for entry in manifest.values():
            if not isinstance(entry, dict) or entry.get("filename") != locked_target.name:
                continue
            entry_state = str(entry.get("state") or MANIFEST_STATE_STAGED).strip().lower()
            if entry_state in _TOMBSTONE_STATES:
                return False, None
        if expected_revision is not None:
            try:
                current = _read_editor_markdown(locked_target)
            except (OSError, UnicodeDecodeError) as exc:
                raise MarkdownEditConflictError from exc
            if markdown_edit_revision(current) != expected_revision:
                raise MarkdownEditConflictError
        if not _StagedArchiveBudget(root).reserve(locked_target.name, validation.byte_size):
            return False, dataclass_replace(validation, ok=False, errors=(_STAGED_ARCHIVE_FULL,))
        content_sha256 = hashlib.sha256(final_markdown.encode("utf-8")).hexdigest()
        backup = _backup_archive_file(locked_target)
        try:
            atomic_write_text(locked_target, final_markdown, mode=0o600)
        except BaseException:
            _remove_archive_file(backup)
            raise
        try:
            store.mark_file_edited(
                locked_target.name,
                title=validation.title,
                source=validation.source,
                author=validation.author,
                published=validation.published,
                content_sha256=content_sha256,
                empty_content=is_empty,
                char_count=validation.char_count,
            )
        except BaseException:
            _restore_archive_file(backup, locked_target)
            raise
        _remove_archive_file(backup)
    return True, validation


@dataclass(frozen=True)
class PresetMarkdownValidation:
    """Deterministic format validation result for an edited `1.` fixed-answer preset card."""

    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    preset_id: str
    title: str
    aliases: tuple[str, ...]
    applicability: str
    body: str
    char_count: int
    body_bytes: int
    byte_size: int


def _strip_inline_code_and_check_backticks(line: str) -> tuple[str, bool]:
    """Strip balanced CommonMark inline code spans on a line and report unclosed backticks."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] == "`":
            out.append("  ")
            i += 2
            continue
        if ch == "`":
            run = 1
            while i + run < n and line[i + run] == "`":
                run += 1
            j = i + run
            found_close = -1
            while j < n:
                if line[j] == "`":
                    close_run = 1
                    while j + close_run < n and line[j + close_run] == "`":
                        close_run += 1
                    if close_run == run:
                        found_close = j + close_run
                        break
                    j += close_run
                else:
                    j += 1
            if found_close == -1:
                return "".join(out), True
            out.append(" ")
            i = found_close
            continue
        out.append(ch)
        i += 1
    return "".join(out), False


def _split_markdown_table_cells(line: str, *, allow_single: bool = False) -> list[str] | None:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells = re.split(r"(?<!\\)\|", stripped)
    if not allow_single and len(cells) < 2:
        return None
    return [cell.strip() for cell in cells]


def _is_table_separator_row(cells: Sequence[str]) -> bool:
    return bool(cells) and all(bool(_TABLE_SEP_CELL_RE.match(cell)) for cell in cells)


def read_preset_markdown_by_id(
    corpus_dir: Path | None,
    dynamic_presets_dir: Path | None,
    preset_id: str,
) -> tuple[PresetDocument, str, PresetCatalog] | None:
    """Safely load a `1.` preset card and its current raw Markdown by `preset_id`."""
    clean_id = str(preset_id or "").strip()
    if not clean_id or not _PRESET_ID_RE.match(clean_id):
        return None
    eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
    catalog, _ = _load_presets_safely(eff_static, eff_dynamic)
    preset = catalog.get_by_id(clean_id)
    if preset is None:
        return None
    raw_text = ""
    if preset.source_path is not None and preset.source_path.is_file():
        try:
            raw_text = preset.source_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw_text = ""
    if not raw_text:
        raw_text = render_preset_markdown(
            preset_id=preset.preset_id,
            title=preset.title,
            aliases=preset.aliases,
            applicability=preset.applicability,
            body=preset.body,
        )
    return preset, raw_text, catalog


def validate_preset_markdown(
    raw_markdown: str,
    *,
    expected_preset_id: str,
    catalog: PresetCatalog | None = None,
    policy_catalog: PolicyCatalog | None = None,
) -> PresetMarkdownValidation:
    """Strictly validate YAML frontmatter, preset schema, alias uniqueness, and Markdown syntax."""
    normalized = str(raw_markdown or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    errors: list[str] = []
    warnings: list[str] = []

    if "\x00" in normalized:
        errors.append("文档包含非法空字符（NUL）。")
    if not normalized.strip():
        errors.append("卡片内容不能为空。")

    encoded_bytes = normalized.encode("utf-8")
    byte_size = len(encoded_bytes)
    if byte_size > MAX_PRESET_FILE_BYTES:
        errors.append(f"卡片文件超过 64 KiB 大小上限（当前 {byte_size:,} 字节）。")

    preset_id = ""
    title = ""
    aliases: list[str] = []
    applicability = ""
    body = ""

    if normalized.strip():
        first_line = normalized.split("\n", 1)[0].strip()
        if first_line != "---":
            errors.append("缺少 YAML Frontmatter 头部（文档首行须以 --- 开头并包含 id、title、aliases 字段）。")
            body = normalized.strip()
        else:
            fm_match = FRONTMATTER_RE.match(normalized)
            if fm_match is None:
                errors.append("YAML Frontmatter 缺少结束分隔线 ---。")
                body = ""
            else:
                raw_yaml = fm_match.group(1) or ""
                body = normalized[fm_match.end() :].strip()
                parsed_yaml: object = None
                yaml_ok = True
                if _yaml is not None:
                    try:
                        parsed_yaml = _yaml.safe_load(raw_yaml)
                    except _yaml.YAMLError as exc:
                        yaml_ok = False
                        mark = getattr(exc, "problem_mark", None)
                        if mark is not None:
                            errors.append(
                                f"YAML Frontmatter 语法错误（第 {mark.line + 2} 行第 {mark.column + 1} 列）。"
                            )
                        else:
                            errors.append("YAML Frontmatter 语法错误，请检查键值与缩进格式。")
                else:
                    parsed_yaml = _fallback_parse_yaml_mapping(raw_yaml)

                if yaml_ok:
                    if not isinstance(parsed_yaml, dict):
                        errors.append("YAML Frontmatter 必须是键值对映射（key: value）。")
                    else:
                        raw_id = parsed_yaml.get("id")
                        preset_id = str(raw_id).strip() if isinstance(raw_id, str) else ""
                        if not preset_id:
                            errors.append("YAML Frontmatter 缺少必填的字符串字段 id。")
                        elif not _PRESET_ID_RE.match(preset_id):
                            errors.append("Frontmatter 中的 id 格式非法（仅允许 3–64 位字母、数字、下划线或连字符）。")
                        elif expected_preset_id and preset_id != expected_preset_id:
                            errors.append(
                                f"Frontmatter 中的 id（{preset_id}）须与当前卡片 ID（{expected_preset_id}）保持一致，不允许篡改卡片 ID。"
                            )

                        raw_title = parsed_yaml.get("title")
                        if not isinstance(raw_title, str) or not raw_title.strip():
                            errors.append("YAML Frontmatter 缺少非空字符串字段 title。")
                        else:
                            title = raw_title.strip()
                            if "\n" in title:
                                errors.append("Frontmatter 中的 title 必须为单行文本。")
                            elif len(title) < 2 or len(title) > 80:
                                errors.append("Frontmatter 中的 title 长度需在 2–80 个字符之间。")

                        raw_aliases = parsed_yaml.get("aliases")
                        if raw_aliases is None:
                            errors.append("YAML Frontmatter 缺少 aliases 列表字段（至少写为 aliases: []）。")
                        elif not isinstance(raw_aliases, list):
                            errors.append("Frontmatter 中的 aliases 字段必须是 YAML 列表。")
                        else:
                            other_alias_owner: dict[str, PresetDocument] = {}
                            if catalog is not None:
                                for existing in catalog.presets:
                                    if existing.preset_id == expected_preset_id:
                                        continue
                                    for ex_alias in existing.aliases:
                                        norm_ex = normalize_alias_text(ex_alias)
                                        if norm_ex:
                                            other_alias_owner[norm_ex] = existing

                            seen_norm: set[str] = set()
                            invalid_alias_found = False
                            for item in raw_aliases:
                                if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                                    invalid_alias_found = True
                                    continue
                                text = str(item).strip()
                                if not text or "\n" in text:
                                    invalid_alias_found = True
                                    continue
                                norm_key = normalize_alias_text(text)
                                if not norm_key:
                                    invalid_alias_found = True
                                    continue
                                if norm_key in seen_norm:
                                    warnings.append(f"aliases 中存在归一化重复项「{text}」，保存时将自动去重。")
                                    continue
                                collision = other_alias_owner.get(norm_key)
                                if collision is not None:
                                    errors.append(
                                        f"触发别名「{text}」与另一张卡片「{collision.title}」（{collision.preset_id}）冲突，请修改。"
                                    )
                                    continue
                                seen_norm.add(norm_key)
                                aliases.append(text)
                            if invalid_alias_found:
                                errors.append("Frontmatter 中的 aliases 列表包含空白、换行或非字符串条目。")
                            if not aliases and not invalid_alias_found:
                                warnings.append("aliases 为空：卡片无法通过精确别名直返，仅能依靠决策路由匹配。")

                        raw_app = parsed_yaml.get("applicability")
                        if raw_app is None:
                            applicability = ""
                            warnings.append("未填写 applicability 适用边界说明，建议补充以防决策路由误触发。")
                        elif not isinstance(raw_app, str):
                            errors.append("Frontmatter 中的 applicability 字段必须是字符串。")
                        else:
                            applicability = " ".join(raw_app.split())
                            if not applicability:
                                warnings.append("applicability 适用边界为空，建议补充。")

    if normalized.strip() and len(body.strip()) < 2:
        errors.append("Markdown 正文为空或过短（至少 2 个字符），请补充完整回复内容。")

    if body:
        body_lines = body.splitlines()
        open_fence_char = ""
        open_fence_len = 0
        open_fence_line = 0
        heading_no_space_lines: list[int] = []
        heading_too_deep_lines: list[int] = []
        unclosed_backtick_lines: list[int] = []
        unbalanced_bold_lines: list[int] = []
        broken_link_lines: list[int] = []
        unsafe_link_lines: list[int] = []
        dangerous_html_lines: list[int] = []
        table_mismatch_lines: list[int] = []
        image_count = 0

        non_fence_lines: list[tuple[int, str]] = []
        for idx, line in enumerate(body_lines, start=1):
            fence_match = _FENCE_LINE_RE.match(line)
            if fence_match is not None:
                marker = fence_match.group(1)
                rest = fence_match.group(2).strip()
                if not open_fence_char:
                    open_fence_char = marker[0]
                    open_fence_len = len(marker)
                    open_fence_line = idx
                    continue
                if marker[0] == open_fence_char and len(marker) >= open_fence_len and not rest:
                    open_fence_char = ""
                    open_fence_len = 0
                    open_fence_line = 0
                    continue
            if open_fence_char:
                continue

            non_fence_lines.append((idx, line))

            if _HEADING_TOO_DEEP_RE.match(line):
                heading_too_deep_lines.append(idx)
            elif _HEADING_NO_SPACE_RE.match(line):
                heading_no_space_lines.append(idx)

            stripped_line, has_unclosed_bt = _strip_inline_code_and_check_backticks(line)
            if has_unclosed_bt:
                unclosed_backtick_lines.append(idx)

            if _DANGEROUS_HTML_RE.search(stripped_line):
                dangerous_html_lines.append(idx)

            # Check unbalanced bold (`**`) outside inline code, escaped asterisks, and `***` rules.
            if not _THEMATIC_BREAK_ASTERISK_RE.match(stripped_line):
                bold_probe = stripped_line.replace("\\*", "  ")
                if bold_probe.count("**") % 2 != 0:
                    unbalanced_bold_lines.append(idx)

            if _UNSAFE_AUTOLINK_RE.search(stripped_line):
                if idx not in unsafe_link_lines:
                    unsafe_link_lines.append(idx)

            for link_match in _MD_LINK_RE.finditer(stripped_line):
                is_img = bool(link_match.group(1))
                target = link_match.group(3).strip()
                if is_img:
                    image_count += 1
                if not target:
                    broken_link_lines.append(idx)
                else:
                    unwrapped = target.strip("<>").strip()
                    lower_target = "".join(ch for ch in unwrapped.lower() if ord(ch) > 0x20)
                    if lower_target.startswith(("javascript:", "data:", "vbscript:")):
                        if idx not in unsafe_link_lines:
                            unsafe_link_lines.append(idx)

        # Validate Markdown pipe-table column alignment across consecutive table blocks.
        i = 0
        while i + 1 < len(non_fence_lines):
            line_no, raw_line = non_fence_lines[i]
            next_no, next_line = non_fence_lines[i + 1]
            if next_no == line_no + 1:
                header_cells = _split_markdown_table_cells(raw_line)
                sep_cells = _split_markdown_table_cells(next_line)
                if header_cells is not None and sep_cells is not None and _is_table_separator_row(sep_cells):
                    expected_cols = len(header_cells)
                    if len(sep_cells) != expected_cols:
                        table_mismatch_lines.append(next_no)
                    j = i + 2
                    prev_no = next_no
                    while j < len(non_fence_lines) and non_fence_lines[j][0] == prev_no + 1:
                        row_no, row_line = non_fence_lines[j]
                        row_cells = _split_markdown_table_cells(row_line, allow_single=True)
                        if row_cells is None:
                            break
                        if len(row_cells) != expected_cols:
                            table_mismatch_lines.append(row_no)
                        prev_no = row_no
                        j += 1
                    i = j
                    continue
            i += 1

        def _fmt_lines(lines: Sequence[int]) -> str:
            shown = "、".join(str(n) for n in lines[:3])
            return f"{shown} 等" if len(lines) > 3 else shown

        if open_fence_char:
            errors.append(
                f"正文第 {open_fence_line} 行开始的代码块围栏（{open_fence_char * open_fence_len}）未闭合。"
            )
        if heading_too_deep_lines:
            errors.append(
                f"正文第 {_fmt_lines(heading_too_deep_lines)} 行标题层级超过 6 级（Markdown 仅支持 # 到 ######）。"
            )
        if heading_no_space_lines:
            errors.append(
                f"正文第 {_fmt_lines(heading_no_space_lines)} 行标题符号“#”后缺少空格，不符合标准 Markdown 标题语法。"
            )
        if unclosed_backtick_lines:
            errors.append(
                f"正文第 {_fmt_lines(unclosed_backtick_lines)} 行存在未闭合的行内代码反引号（`）。"
            )
        if unbalanced_bold_lines:
            errors.append(
                f"正文第 {_fmt_lines(unbalanced_bold_lines)} 行存在未闭合的加粗标记（**）。"
            )
        if broken_link_lines:
            errors.append(
                f"正文第 {_fmt_lines(broken_link_lines)} 行存在空目标的 Markdown 链接/图片语法（[]()）。"
            )
        if unsafe_link_lines:
            errors.append(
                f"正文第 {_fmt_lines(unsafe_link_lines)} 行包含不安全的链接协议（禁止 javascript: 或 data:）。"
            )
        if dangerous_html_lines:
            errors.append(
                f"正文第 {_fmt_lines(dangerous_html_lines)} 行包含禁止的原始 HTML 标签（如 <script>/<iframe>/<style>）。"
            )
        if table_mismatch_lines:
            errors.append(
                f"正文第 {_fmt_lines(table_mismatch_lines)} 行 Markdown 表格列数与表头不一致。"
            )
        if image_count > 0:
            warnings.append(
                f"正文包含 {image_count} 处 Markdown 图片语法，微信客服纯文本回复不会展示图片。"
            )

    body_bytes = len(body.encode("utf-8"))
    if body and body_bytes > _MAX_PRESET_WECHAT_BYTES:
        errors.append(
            f"回复正文超出微信客服单条消息上限（当前 {body_bytes:,} 字节，上限 {_MAX_PRESET_WECHAT_BYTES} UTF-8 字节）。"
        )

    if normalized.strip():
        guardrail_reasons = preset_pii_and_oneoff_guardrails(
            title=title,
            aliases=aliases,
            applicability=applicability,
            body=body,
            policy_catalog=policy_catalog,
        )
        for reason in guardrail_reasons:
            if reason not in errors:
                errors.append(reason)

    final_markdown = normalized if normalized.endswith("\n") else (normalized + "\n")
    return PresetMarkdownValidation(
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        preset_id=preset_id or expected_preset_id,
        title=title,
        aliases=tuple(aliases),
        applicability=applicability,
        body=body,
        char_count=len(body),
        body_bytes=body_bytes,
        byte_size=len(final_markdown.encode("utf-8")),
    )


def save_edited_preset_markdown(
    *,
    corpus_dir: Path,
    dynamic_presets_dir: Path,
    preset_id: str,
    raw_markdown: str,
    expected_revision: str,
    policy_catalog: PolicyCatalog | None = None,
    reload_presets: Callable[[], object] | None = None,
) -> tuple[bool, PresetMarkdownValidation]:
    """Check the editor snapshot and atomically save while the caller holds the preset lock."""
    loaded = read_preset_markdown_by_id(corpus_dir, dynamic_presets_dir, preset_id)
    if loaded is None:
        raise MarkdownEditConflictError
    preset, current, catalog = loaded
    if markdown_edit_revision(current, is_dynamic=preset.is_dynamic) != expected_revision:
        raise MarkdownEditConflictError
    validation = validate_preset_markdown(
        raw_markdown,
        expected_preset_id=preset.preset_id,
        catalog=catalog,
        policy_catalog=policy_catalog,
    )
    if not validation.ok:
        return False, validation

    snapshot = snapshot_dynamic_preset_files(dynamic_presets_dir, validation.preset_id)
    written_path: Path | None = None
    try:
        written_path = write_dynamic_preset(
            dynamic_presets_dir,
            preset_id=validation.preset_id,
            title=validation.title,
            aliases=validation.aliases,
            applicability=validation.applicability,
            body=validation.body,
        )
        eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
        PresetCatalog.from_corpus_dirs(eff_static, eff_dynamic)
        if reload_presets is not None:
            reload_presets()
    except ValueError:
        try:
            restore_dynamic_preset_files(
                dynamic_presets_dir,
                validation.preset_id,
                snapshot,
                written_path,
            )
        except OSError:
            pass
        return False, dataclass_replace(
            validation,
            ok=False,
            errors=validation.errors
            + ("保存后检测到预设卡片 ID 或触发别名冲突，已自动回滚，请刷新后重试。",),
        )
    except OSError:
        try:
            restore_dynamic_preset_files(
                dynamic_presets_dir,
                validation.preset_id,
                snapshot,
                written_path,
            )
        except OSError:
            pass
        return False, dataclass_replace(
            validation,
            ok=False,
            errors=validation.errors + ("写入或校验动态预设目录时发生磁盘异常，已自动回滚，请稍后重试。",),
        )
    return True, validation


def _is_safe_corpus_filename(filename: str) -> bool:
    clean = str(filename or "").strip()
    if (
        not clean
        or "/" in clean
        or "\\" in clean
        or ".." in clean
        or clean.startswith(".")
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean)
        or not clean.lower().endswith(".md")
    ):
        return False
    stem = clean[:-3]
    return stem.startswith(("0.", "9.")) and bool(stem[2:].strip())


def read_corpus_markdown_file(
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None,
    filename: str,
) -> tuple[str, str, bool] | None:
    """Safely read a `0.*.md` or `9.*.md` corpus document from active corpus directories."""
    clean_name = str(filename or "").strip()
    if not _is_safe_corpus_filename(clean_name):
        return None
    eff_corpus_dir, eff_dynamic_corpus_dir = resolve_active_corpus_dirs(
        Path(corpus_dir),
        dynamic_corpus_dir,
    )
    corpus_seeded = dynamic_corpus_dir is not None and eff_dynamic_corpus_dir is None

    candidates: list[tuple[Path, bool]] = []
    if eff_dynamic_corpus_dir is not None:
        candidates.append((Path(eff_dynamic_corpus_dir), True))
    candidates.append((Path(eff_corpus_dir), corpus_seeded))

    for directory, is_dyn in candidates:
        if not directory.is_dir():
            continue
        root = directory.resolve()
        raw_target = root / clean_name
        if raw_target.is_symlink():
            continue
        try:
            resolved = raw_target.resolve()
        except OSError:
            continue
        if resolved.parent != root or not resolved.is_file():
            continue
        try:
            content = _read_editor_markdown(resolved)
        except (OSError, UnicodeDecodeError):
            return None
        return resolved.name, content, is_dyn
    return None


def validate_corpus_markdown(
    raw_markdown: str,
    *,
    filename: str = "",
    prefix: str = "",
) -> StagedMarkdownValidation:
    """Validate `0.` / `9.` corpus Markdown (frontmatter, body, dangerous HTML, safe filename)."""
    base = validate_staged_markdown(raw_markdown, filename=filename)
    errors = list(base.errors)
    warnings = list(base.warnings)

    clean_name = str(filename or "").strip()
    clean_prefix = str(prefix or "").strip()
    if clean_prefix in {"0", "0."}:
        norm_prefix = "0."
    elif clean_prefix in {"9", "9."}:
        norm_prefix = "9."
    else:
        norm_prefix = ""

    if clean_name:
        if not _is_safe_corpus_filename(clean_name):
            errors.append("文件名不合法，须以 0. 或 9. 开头、以 .md 结尾且不含路径分隔符。")
        elif norm_prefix and not clean_name.startswith(norm_prefix):
            errors.append(f"文件名（{clean_name}）须以所选前缀 {norm_prefix} 开头。")

    normalized = base.normalized_markdown
    if _DANGEROUS_HTML_RE.search(normalized):
        errors.append("文档包含禁止的原始 HTML 标签（script / iframe / style / object / embed）。")
    if _UNSAFE_AUTOLINK_RE.search(normalized):
        errors.append("文档包含不安全的链接协议（禁止 javascript: / data: / vbscript:）。")
    for link_match in _MD_LINK_RE.finditer(normalized):
        target = link_match.group(3).strip().strip("<>").strip()
        lower_target = "".join(ch for ch in target.lower() if ord(ch) > 0x20)
        if lower_target.startswith(("javascript:", "data:", "vbscript:")):
            errors.append("文档包含不安全的 Markdown 链接协议（禁止 javascript: / data: / vbscript:）。")
            break

    return dataclass_replace(
        base,
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def default_corpus_starter_markdown(
    prefix: str,
    *,
    default_source_url: str = "https://www.lib.stu.edu.cn/",
) -> str:
    clean = "9." if str(prefix or "").strip().startswith("9") else "0."
    if clean == "9.":
        return (
            "---\n"
            'title: "新背景参考资料"\n'
            'source: ""\n'
            "---\n\n"
            "## 背景概述\n\n"
            "请在此填写供馆员查阅的背景参考资料（9.* 文档不会进入向量检索）。\n"
        )
    safe_url = str(default_source_url or "").strip() or "https://www.lib.stu.edu.cn/"
    return (
        "---\n"
        'title: "新向量检索文档"\n'
        f"source: {json.dumps(safe_url, ensure_ascii=False)}\n"
        "---\n\n"
        "## 业务说明\n\n"
        "请在此编写规范的图书馆业务说明，保存后将自动触发后台向量索引重建与热重载。\n"
    )


def validate_preset_for_create_or_import(
    raw_markdown: str,
    *,
    catalog: PresetCatalog | None = None,
    allow_existing_id: bool = False,
    policy_catalog: PolicyCatalog | None = None,
) -> PresetMarkdownValidation:
    """Validate a new or directly imported `1.` preset card with deterministic guardrails and 1800 B cap."""
    base = validate_preset_markdown(
        raw_markdown,
        expected_preset_id="",
        catalog=None,
        policy_catalog=policy_catalog,
    )
    errors = list(base.errors)
    warnings = list(base.warnings)

    effective_catalog = catalog if catalog is not None else PresetCatalog([])
    if base.preset_id:
        existing = effective_catalog.get_by_id(base.preset_id)
        if existing is not None and not allow_existing_id:
            mode = "create"
            target_id = ""
        elif existing is not None and allow_existing_id:
            mode = "merge"
            target_id = base.preset_id
        else:
            mode = "create"
            target_id = ""
        guardrail_kwargs = _filter_supported_kwargs(
            deterministic_preset_guardrails,
            {"policy_catalog": policy_catalog},
        )
        guardrail_reasons = deterministic_preset_guardrails(
            mode=mode,
            target_preset_id=target_id,
            preset_id=base.preset_id,
            title=base.title,
            aliases=base.aliases,
            applicability=base.applicability,
            body=base.body,
            catalog=effective_catalog,
            **guardrail_kwargs,
        )
        for reason in guardrail_reasons:
            if reason not in errors:
                errors.append(reason)

    return dataclass_replace(
        base,
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def default_preset_starter_markdown() -> str:
    return (
        "---\n"
        'id: "preset_custom_topic"\n'
        'title: "示例业务咨询"\n'
        "aliases:\n"
        '  - "示例问题"\n'
        'applicability: "仅适用于读者询问该项业务的常规公开规则说明，不适用于个人账号异常排障"\n'
        "---\n"
        "请在此编写标准回复正文（控制在 1800 UTF-8 字节以内，不含个人隐私信息）。\n"
    )


def default_template_starter_markdown() -> str:
    return render_template_markdown(
        template_id="custom_notice",
        title="自定义固定模板",
        slot="custom",
        required=False,
        enabled=True,
        description="用于特定场景的自定义固定回复文案",
        body="您好！请在此填写自定义固定回复正文（控制在 1800 UTF-8 字节以内）。",
    )


def default_filter_rule_starter_markdown() -> str:
    return render_filter_rule_markdown(
        rule_id="custom_filter_rule",
        title="自定义过滤规则",
        category="invalid",
        reason="custom_filter_rule",
        priority=60,
        enabled=True,
        exact_tokens=(),
        patterns=(r"^示例测试词[！!]?$",),
        exclude_patterns=(),
        notes="请在此补充规则用途与维护说明（禁止使用 .* / .+ 或嵌套量词）。",
    )


def default_prompt_starter_markdown() -> str:
    return render_prompt_markdown(
        prompt_id="custom_prompt_helper",
        title="自定义 LLM 提示词",
        slot="custom",
        required=False,
        enabled=True,
        description="用于扩展业务的自定义 LLM 系统提示词",
        body="你是高校图书馆智能客服助手，请严格依据馆内公开规则与事实用简洁中文回答读者问题。",
    )


def default_policy_starter_markdown() -> str:
    return render_policy_markdown(
        policy_id="custom_policy_rule",
        title="自定义策略配置",
        slot="custom",
        required=False,
        enabled=True,
        description="自定义规则与正则配置",
        config={"patterns": [r"^示例匹配词$"]},
        notes="请在此补充自定义策略用途与变更说明（所有 *_patterns 正则均会执行 ReDoS 安全校验）。",
    )


def ensure_filters_dir_initialized(
    filters_dir: Path,
    *,
    seed_assets_dir: Path | None = None,
) -> None:
    """Materialize default filter rules on first write if `filters_dir` has never been created."""
    dir_path = Path(filters_dir)
    if dir_path.exists():
        return
    dir_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(dir_path, 0o700)
    except OSError:
        pass

    seed_filters = (Path(seed_assets_dir) / "filters") if seed_assets_dir is not None else None
    copied_any = False
    if seed_filters is not None and seed_filters.is_dir():
        for src in sorted(seed_filters.glob("*.md")):
            if src.is_symlink() or not src.is_file():
                continue
            try:
                content = src.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            atomic_write_text(dir_path / src.name, content, mode=0o600, dir_mode=0o700)
            copied_any = True

    if not copied_any:
        for doc in FilterRuleCatalog.default().rules:
            atomic_write_text(
                dir_path / f"{doc.rule_id}.md",
                doc.raw_markdown or render_filter_rule_markdown(doc),
                mode=0o600,
                dir_mode=0o700,
            )


class FilterEvalUnavailable(RuntimeError):
    """The active eval bank cannot be used to check a filter rule change."""


def run_filter_eval_regression(
    preview_catalog: FilterRuleCatalog,
    *,
    eval_cases_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return regression failures, or raise if the active eval bank is unavailable."""
    path = Path(eval_cases_path) if eval_cases_path is not None else DEFAULT_EVAL_CASES_PATH
    try:
        cases = load_eval_cases(path, split="all")
    except FileNotFoundError as exc:
        raise FilterEvalUnavailable("评测题库文件缺失，无法执行回归校验。") from exc
    except (OSError, ValueError) as exc:
        _LOGGER.warning("Cannot run filter eval regression for %s: %s", path, exc)
        raise FilterEvalUnavailable("评测题库无法读取或格式错误，无法执行回归校验。") from exc
    if not cases:
        raise FilterEvalUnavailable("评测题库没有用例，无法执行回归校验。")

    failures: list[dict[str, Any]] = []
    for case in cases:
        decision = classify_message(
            msg_type=case.msg_type,
            content=case.question,
            event=case.event,
            rule_catalog=preview_catalog,
        )
        if case.expected_filter_category:
            if decision.category != case.expected_filter_category:
                failures.append(
                    {
                        "case_id": case.case_id,
                        "question": case.question or f"[{case.msg_type}:{case.event}]",
                        "expected": case.expected_filter_category,
                        "actual": decision.category,
                        "reason": f"预期分类 {case.expected_filter_category}，实际 {decision.category}（{decision.reason}）",
                    }
                )
        elif case.category in {"answer", "clarify", "staff", "abstain"} and case.msg_type == "text":
            if decision.category != "question":
                failures.append(
                    {
                        "case_id": case.case_id,
                        "question": case.question,
                        "expected": "question",
                        "actual": decision.category,
                        "reason": f"正常读者提问被误拦截为 {decision.category}（{decision.reason}）",
                    }
                )
    return failures


class _ZipDirectoryTooLarge(zipfile.BadZipFile):
    pass


def _preflight_zip_directory(
    payload: bytes, *, max_directory_bytes: int, max_entries: int,
) -> io.BytesIO:
    """Bound the directory that ZipFile will read and parse into ZipInfo objects."""
    stream = io.BytesIO(payload)
    try:
        # Use ZipFile's bounded footer lookup so it cannot pick a different end record.
        end_record = zipfile._EndRecData(stream)
    except OSError as exc:
        raise zipfile.BadZipFile("Cannot read ZIP end record") from exc
    if end_record is None or len(end_record[zipfile._ECD_COMMENT]) != end_record[zipfile._ECD_COMMENT_SIZE]:
        raise zipfile.BadZipFile("Missing or truncated ZIP end record")

    directory_bytes = end_record[zipfile._ECD_SIZE]
    declared_entries = end_record[zipfile._ECD_ENTRIES_TOTAL]
    if directory_bytes > max_directory_bytes or declared_entries > max_entries:
        raise _ZipDirectoryTooLarge("ZIP directory exceeds import limits")
    if (
        end_record[zipfile._ECD_DISK_NUMBER]
        or end_record[zipfile._ECD_DISK_START]
        or end_record[zipfile._ECD_ENTRIES_THIS_DISK] != declared_entries
    ):
        raise zipfile.BadZipFile("Unsupported split ZIP archive")

    directory_end = end_record[zipfile._ECD_LOCATION]
    if (
        end_record[zipfile._ECD_SIGNATURE] == zipfile.stringEndArchive64
        and payload.startswith(zipfile.stringEndArchive, directory_end)
    ):
        # Older Python versions leave the location at the classic record for ZIP64.
        directory_end -= zipfile.sizeEndCentDir64 + zipfile.sizeEndCentDir64Locator
    position = directory_end - directory_bytes
    if position < end_record[zipfile._ECD_OFFSET]:
        raise zipfile.BadZipFile("Invalid ZIP directory offset")

    entries = 0
    while position < directory_end:
        if entries == max_entries:
            raise _ZipDirectoryTooLarge("ZIP directory contains too many entries")
        if (
            directory_end - position < _ZIP_DIRECTORY_HEADER.size
            or not payload.startswith(zipfile.stringCentralDir, position)
        ):
            raise zipfile.BadZipFile("Invalid ZIP directory header")
        name_bytes, extra_bytes, comment_bytes = _ZIP_DIRECTORY_HEADER.unpack_from(payload, position)
        position += _ZIP_DIRECTORY_HEADER.size + name_bytes + extra_bytes + comment_bytes
        if position > directory_end:
            raise zipfile.BadZipFile("Truncated ZIP directory entry")
        entries += 1
    if entries != declared_entries:
        raise zipfile.BadZipFile("ZIP directory entry count does not match end record")
    return stream


def _read_bounded_zip_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, *, max_bytes: int) -> bytes:
    if info.file_size > max_bytes:
        raise ValueError("zip_entry_too_large")
    out = bytearray()
    with zf.open(info, "r") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise ValueError("zip_entry_too_large")
            out.extend(chunk)
    return bytes(out)


def unpack_asset_upload_entries(
    uploads: Sequence[tuple[str, bytes]],
) -> tuple[list[tuple[str, str, bytes]], list[str], bool]:
    """Safely expand uploaded `.md`/`.markdown` and `.zip` bundles with Zip Slip & Zip Bomb guards.

    Returns ``(entries, skip_errors, unsafe_zip_detected)``, where each entry is
    ``(hint_dir, base_filename, raw_bytes)``.
    """
    entries: list[tuple[str, str, bytes]] = []
    errors: list[str] = []
    total_extracted_bytes = 0

    for raw_name, raw_bytes in uploads:
        safe_base = Path(str(raw_name or "")).name
        suffix = Path(safe_base).suffix.lower()
        if suffix == ".zip":
            if not raw_bytes:
                errors.append(f"已跳过空压缩包：{safe_base}")
                continue
            try:
                stream = _preflight_zip_directory(
                    raw_bytes,
                    max_directory_bytes=_MAX_ZIP_IMPORT_DIRECTORY_BYTES,
                    max_entries=_MAX_ZIP_IMPORT_ENTRIES,
                )
                zf = zipfile.ZipFile(stream, "r")
            except _ZipDirectoryTooLarge:
                return [], [f"压缩包目录大小或条目数超出安全上限：{safe_base}"], True
            except zipfile.BadZipFile:
                return [], [f"压缩包损坏或格式非法：{safe_base}"], True
            with zf:
                all_infos = zf.infolist()
                for info in all_infos:
                    entry_name = info.filename
                    if (
                        entry_name.startswith("/")
                        or entry_name.startswith("\\")
                        or "\\" in entry_name
                        or ".." in PurePosixPath(entry_name).parts
                    ):
                        return [], [f"压缩包包含非法路径穿越条目：{entry_name}"], True
                    if stat.S_ISLNK(info.external_attr >> 16):
                        return [], [f"压缩包包含禁止的符号链接条目：{entry_name}"], True

                for info in all_infos:
                    if info.is_dir():
                        continue
                    parts = PurePosixPath(info.filename).parts
                    if not parts or any(p == "__MACOSX" for p in parts):
                        continue
                    leaf = parts[-1]
                    if leaf.startswith("."):
                        continue
                    if Path(leaf).suffix.lower() not in {".md", ".markdown"}:
                        errors.append(f"压缩包内跳过非 Markdown 文件：{leaf}")
                        continue
                    if len(entries) >= MAX_ZIP_IMPORT_FILES:
                        return [], [f"压缩包内 Markdown 文件数量超过上限（{MAX_ZIP_IMPORT_FILES}）"], True
                    remaining = MAX_ZIP_IMPORT_TOTAL_BYTES - total_extracted_bytes
                    if remaining <= 0:
                        return [], ["压缩包解压总大小超出安全上限（8 MiB）"], True
                    cap = min(MAX_UPLOAD_FILE_BYTES, remaining)
                    try:
                        data = _read_bounded_zip_entry(zf, info, max_bytes=cap)
                    except ValueError:
                        return [], [f"压缩包条目超出大小限制（单文件 ≤ 512 KiB，总量 ≤ 8 MiB）：{leaf}"], True
                    total_extracted_bytes += len(data)
                    hint_dir = ""
                    for seg in reversed(parts[:-1]):
                        seg_low = seg.strip().lower()
                        if seg_low in {"corpus", "presets", "templates", "filters", "prompts", "policies", "staged"}:
                            hint_dir = seg_low
                            break
                    entries.append((hint_dir, leaf, data))
        elif suffix in {".md", ".markdown"}:
            if not raw_bytes or not raw_bytes.strip():
                errors.append(f"已跳过空文件：{safe_base}")
                continue
            if len(raw_bytes) > MAX_UPLOAD_FILE_BYTES:
                errors.append(f"文件超过 512 KiB 上限：{safe_base}")
                continue
            entries.append(("", safe_base, raw_bytes))
        else:
            errors.append(f"已跳过不支持的文件类型：{safe_base or '(未命名)'}")

    return entries, errors, False


def classify_markdown_asset_layer(hint_dir: str, filename: str, raw_text: str) -> str:
    """Deterministically classify a Markdown file into `tier2|presets|templates|filters|prompts|policies|background|staged`."""
    clean_hint = str(hint_dir or "").strip().lower()
    clean_name = Path(str(filename or "")).name

    if clean_hint == "presets":
        return "presets"
    if clean_hint == "templates":
        return "templates"
    if clean_hint == "filters":
        return "filters"
    if clean_hint == "prompts":
        return "prompts"
    if clean_hint == "policies":
        return "policies"
    if clean_hint == "corpus":
        if clean_name.startswith("0."):
            return "tier2"
        if clean_name.startswith("9."):
            return "background"

    if clean_name.startswith("0."):
        return "tier2"
    if clean_name.startswith("1."):
        return "presets"
    if clean_name.startswith("9."):
        return "background"

    try:
        meta, _ = split_frontmatter(raw_text)
    except Exception:
        meta = {}

    if isinstance(meta, dict) and meta:
        cat = str(meta.get("category") or "").strip()
        if cat in VALID_FILTER_CATEGORIES:
            return "filters"
        raw_id = str(meta.get("id") or "").strip()
        raw_slot = str(meta.get("slot") or "").strip()
        if "aliases" in meta and raw_id:
            return "presets"
        if (
            raw_id in REQUIRED_SYSTEM_PROMPT_IDS
            or raw_slot in REQUIRED_SYSTEM_PROMPT_IDS
            or raw_slot in {"prompt", "prompts"}
            or any(key in meta for key in _PROMPT_CLASSIFY_KEYS)
        ):
            return "prompts"
        if (
            raw_id in REQUIRED_SYSTEM_POLICY_IDS
            or raw_slot in REQUIRED_SYSTEM_POLICY_IDS
            or raw_slot in {"policy", "policies"}
            or any(key in meta for key in _POLICY_CLASSIFY_KEYS)
        ):
            return "policies"
        if (
            "slot" in meta
            or "required" in meta
            or raw_id in REQUIRED_SYSTEM_TEMPLATE_IDS
        ):
            return "templates"

    return "staged"


def build_assets_export_zip(
    *,
    scope: str,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None,
    dynamic_presets_dir: Path | None,
    templates_dir: Path | None,
    filters_dir: Path | None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
) -> tuple[bytes, dict[str, int]]:
    """Build a downloadable ZIP archive of active Markdown assets for `scope`."""
    clean_scope = str(scope or "all").strip().lower()
    if clean_scope not in VALID_EXPORT_SCOPES:
        raise ValueError(f"Unsupported export scope: {scope!r}")

    categories = (
        ("corpus", "presets", "templates", "filters", "prompts", "policies")
        if clean_scope == "all"
        else (clean_scope,)
    )
    counts: dict[str, int] = {cat: 0 for cat in categories}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if "corpus" in categories:
            eff_corpus, eff_dyn_corpus = resolve_active_corpus_dirs(Path(corpus_dir), dynamic_corpus_dir)
            merged_corpus: dict[str, Path] = {}
            for directory in (eff_corpus, eff_dyn_corpus):
                if directory is None or not Path(directory).is_dir():
                    continue
                for path in sorted(Path(directory).iterdir()):
                    if (
                        not path.is_symlink()
                        and path.is_file()
                        and path.suffix.lower() == ".md"
                        and (path.name.startswith("0.") or path.name.startswith("9."))
                    ):
                        merged_corpus[path.name] = path
            for name in sorted(merged_corpus):
                try:
                    raw = merged_corpus[name].read_bytes()
                except OSError:
                    continue
                zf.writestr(f"corpus/{name}", raw)
                counts["corpus"] += 1

        if "presets" in categories:
            eff_static_presets, eff_dyn_presets = resolve_active_presets_dirs(
                Path(corpus_dir),
                dynamic_presets_dir,
            )
            _, preset_cards = _load_presets_safely(eff_static_presets, eff_dyn_presets)
            seen_names: set[str] = set()
            for card in preset_cards:
                if not card.raw_markdown:
                    continue
                arc_leaf = Path(card.file_name).name or f"1. {card.preset_id}.md"
                if arc_leaf in seen_names:
                    arc_leaf = f"1. {card.preset_id}.md"
                seen_names.add(arc_leaf)
                zf.writestr(f"presets/{arc_leaf}", card.raw_markdown.encode("utf-8"))
                counts["presets"] += 1

        if "templates" in categories:
            tpl_catalog = TemplateCatalog.from_dir(templates_dir)
            for doc in tpl_catalog.templates:
                raw_text = doc.raw_markdown or render_template_markdown(
                    template_id=doc.template_id,
                    title=doc.title,
                    body=doc.body,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                )
                zf.writestr(f"templates/{doc.template_id}.md", raw_text.encode("utf-8"))
                counts["templates"] += 1

        if "filters" in categories:
            filter_catalog = FilterRuleCatalog.from_dir(filters_dir)
            for doc in filter_catalog.rules:
                raw_text = doc.raw_markdown or render_filter_rule_markdown(doc)
                zf.writestr(f"filters/{doc.rule_id}.md", raw_text.encode("utf-8"))
                counts["filters"] += 1

        if "prompts" in categories:
            prompt_catalog = PromptCatalog.from_dir(prompts_dir)
            for doc in prompt_catalog.prompts:
                raw_text = doc.raw_markdown or render_prompt_markdown(
                    prompt_id=doc.prompt_id,
                    title=doc.title,
                    body=doc.body,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                    extra_meta=doc.extra_meta,
                )
                zf.writestr(f"prompts/{doc.prompt_id}.md", raw_text.encode("utf-8"))
                counts["prompts"] += 1

        if "policies" in categories:
            policy_catalog = PolicyCatalog.from_dir(policies_dir)
            for doc in policy_catalog.policies:
                raw_text = doc.raw_markdown or render_policy_markdown(
                    policy_id=doc.policy_id,
                    title=doc.title,
                    slot=doc.slot,
                    required=doc.required,
                    enabled=doc.enabled,
                    description=doc.description,
                    config=doc.config,
                    notes=doc.notes,
                )
                zf.writestr(f"policies/{doc.policy_id}.md", raw_text.encode("utf-8"))
                counts["policies"] += 1

    return buf.getvalue(), counts


_LINK_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M6.8 9.2a3.2 3.2 0 0 0 4.5 0l1.9-1.9a3.2 3.2 0 0 0-4.5-4.5L7.6 3.9"/>'
    '<path d="M9.2 6.8a3.2 3.2 0 0 0-4.5 0L2.8 8.7a3.2 3.2 0 0 0 4.5 4.5l1.1-1.1"/>'
    "</svg>"
)


def _render_source_link_icon(url: str) -> str:
    safe_url = _safe_http_url(url)
    if not safe_url:
        return ""
    return (
        f'<a class="rag-source-link" href="{_esc(safe_url)}" target="_blank" '
        f'rel="noopener noreferrer" aria-label="打开原文链接" title="打开原文链接">'
        f"{_LINK_ICON_SVG}</a>"
    )


_render_notice = render_notice_html


def _rag_icon(path: str) -> str:
    return (
        '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )


_ICONS = {
    "编辑": _rag_icon("M4 16L17 3l4 4L8 20l-5 1z M14 6l4 4 M13 21h8"),
    "移除": _rag_icon("M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7"),
    "转背景资料": _rag_icon("M3 4h7l2 3h9v13H3z M12 9v8m-3-3 3 3 3-3"),
    "转向量检索": _rag_icon("M3 4h7l2 3h9v13H3z M12 17V9m-3 3 3-3 3 3"),
    "分流": _rag_icon("M12 21v-7L5 7m0 5V7h5 M12 14l7-7m-5 0h5v5"),
    "恢复默认": _rag_icon("M3 4v6h6 M3 10a9 9 0 1 1 2 8"),
    "配置": _rag_icon("M3 7h4m4 0h10M3 17h10m4 0h4M7 5h4v4H7zM13 15h4v4h-4z"),
    "chunks": _rag_icon("M3 4h18v6H3z M3 14h18v6H3z"),
    "关闭": _rag_icon("M5 5l14 14M19 5 5 19"),
    "md": _rag_icon("M2 5h20v14H2z M6 15V9l3 4 3-4v6 M17 9v6m-2-2 2 2 2-2"),
}


def _menu_trigger(label: str) -> str:
    return f'<summary aria-label="{label}" title="{label}">{_ICONS[label]}</summary>'


def _render_rag_row(title: str, identifier: str, body: str, tags: str, *, checkbox: str = "") -> str:
    summary = f'{tags}<span>{_esc(title)}</span>'
    if identifier and identifier != title:
        summary += f' <span class="rag-inline-meta">· {_esc(identifier)}</span>'
    select = f'<label class="rag-row-checkbox">{checkbox}</label>' if checkbox else ""
    return f'<article class="rag-doc-row">{select}{compact_item(summary, body)}</article>'


def _render_create_action(key: str, label: str, href: str) -> str:
    safe_href = _esc(href)
    return action_dialog(
        f"rag-create-{key}",
        f"+ {label}",
        '<div class="panel-note" role="status" data-editor-status></div>'
        f'<div data-rag-create-url="{safe_href}">'
        f'<a class="button button--quiet" href="{safe_href}">打开独立编辑页</a></div>',
        title=label,
    )


def _render_rag_editor_page(body: str, *, title: str, back_href: str) -> str:
    return (
        '<div class="rag-panel-actions">'
        f'<a class="button button--quiet" href="{_esc(back_href)}">返回知识与规则库</a>'
        + action_dialog(
            "rag-markdown-editor", "打开编辑器",
            f'<div class="dashboard-grid">{body}</div>',
            title=title,
            opened=True,
        )
        + "</div>"
    )


def _render_previews(
    row_id: str, title: str, raw_markdown: str, edit_href: str, *,
    meta: str = "", chunks: Sequence[RagChunkCard] | None = None, chunk_label: str = "查看分块卡片",
) -> str:
    edit = (
        f'<a href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑此文档" title="编辑此文档">{_ICONS["编辑"]}</a>'
        if edit_href else ""
    )
    controls = (
        f'<div class="rag-md-actions">{edit}'
        f'<button type="button" data-action-close aria-label="关闭" title="关闭">{_ICONS["关闭"]}</button></div>'
    )
    info = f'<div class="rag-md-pane-bar"><span class="rag-inline-meta">{_esc(meta)}</span></div>' if meta else ""
    markdown = action_dialog(
        f"rag-{row_id}-md", "查看原始 Markdown",
        f'{info}<pre class="rag-md-pre">\n{_esc(raw_markdown)}</pre>',
        title=f"查看原始 Markdown · {title}", icon_svg=_ICONS["md"], header_controls=controls,
    )
    if chunks is None:
        return markdown
    label = f"{chunk_label}（{len(chunks)} 张）"
    return action_dialog(
        f"rag-{row_id}-chunks", label, _render_chunk_cards(chunks), title=f"{label} · {title}", icon_svg=_ICONS["chunks"],
    ) + markdown


def _render_chunk_cards(chunks: Sequence[RagChunkCard]) -> str:
    if not chunks:
        return '<p class="rag-empty">暂无切块内容。</p>'
    items: list[str] = []
    for card in chunks:
        items.append(
            '<article class="rag-chunk-item">'
            '<div class="rag-chunk-head">'
            f'<span class="rag-chunk-path"><span class="rag-chunk-idx">#{card.index}</span>{_esc(card.header_path)}</span>'
            f'<span class="rag-tab-count">{card.char_count:,} 字</span>'
            "</div>"
            f'<p class="rag-chunk-text">{_esc(card.text)}</p>'
            "</article>"
        )
    return f'<div class="rag-chunk-grid">{"".join(items)}</div>'


def _matches_query(query_lower: str, *fields: str) -> bool:
    if not query_lower:
        return True
    return any(query_lower in (field or "").lower() for field in fields)


def _render_filter_test_result_inner(test_result: Mapping[str, Any] | None) -> str:
    if not test_result:
        return ""
    if not test_result.get("ok"):
        errs = test_result.get("validation_errors") or ["试测失败"]
        err_text = "；".join(str(item) for item in errs)
        return f'<div class="rag-tester-error">草稿校验未通过：{_esc(err_text)}</div>'
    draft_note = (
        '<p class="rag-inline-meta">已实时应用当前编辑区未保存草稿（不写入磁盘或数据库）。</p>'
        if test_result.get("draft_applied")
        else ""
    )
    closing_label = "是 (true)" if test_result.get("is_closing_ack") else "否 (false)"
    pairs = (
        ("分流分类", str(test_result.get("category") or "-")),
        ("命中原因", str(test_result.get("reason") or "-")),
        ("结案致谢 (is_closing_ack)", closing_label),
        ("规范化文本", str(test_result.get("normalized_text") or "(空)")),
    )
    cards = "".join(
        f'<div class="rag-tester-kv"><span class="rag-tester-k">{_esc(k)}</span>'
        f'<code class="rag-tester-v">{_esc(v)}</code></div>'
        for k, v in pairs
    )
    return f'{draft_note}<div class="rag-tester-grid">{cards}</div>'


def _render_filter_tester_panel(
    *,
    title: str = "实时消息分流试测面板",
    sample_text: str = "",
    test_result: Mapping[str, Any] | None = None,
    draft_source_id: str = "",
    return_tab: str = "filters",
) -> str:
    draft_attr = f' data-filter-draft-source="{_esc(draft_source_id)}"' if draft_source_id else ""
    result_inner = _render_filter_test_result_inner(test_result)
    result_hidden = "" if result_inner else " hidden"
    btn_label = "使用当前草稿试测" if draft_source_id else "试测分流"
    return (
        '<div class="rag-tester-box">'
        f'<p class="rag-tester-title">{_esc(title)}</p>'
        f'<form class="rag-tester-form" method="post" action="/dashboard/admin/rag/filters/test" '
        f'data-filter-tester-form="1"{draft_attr}>'
        f'<input type="hidden" name="tab" value="{_esc(return_tab)}">'
        '<input type="hidden" name="msg_type" value="text">'
        f'<input class="rag-tester-input" type="text" name="sample_text" value="{_esc(sample_text)}" '
        'placeholder="输入读者消息试测，如：借一本消防急救的书 / 有人晕倒了 / 好的谢谢" required>'
        f'<button class="button button--secondary button--xs" type="submit">{_esc(btn_label)}</button>'
        "</form>"
        f'<div class="rag-tester-result" data-filter-tester-result="1" aria-live="polite"{result_hidden}>'
        f"{result_inner}"
        "</div>"
        "</div>"
    )


def _summarize_policy_doc(doc: PolicyDocument) -> str:
    cfg = doc.config if isinstance(doc.config, Mapping) else {}
    pid = doc.policy_id
    if pid == "learned_guardrails":
        pattern_total = (
            len(cfg.get("personal_case_patterns") or ())
            + len(cfg.get("hard_safety_block_patterns") or ())
            + len(cfg.get("incident_or_error_block_patterns") or ())
        )
        return (
            f"词长 {cfg.get('min_pattern_len', 2)}–{cfg.get('max_pattern_len', 18)} · "
            f"正则上限 {cfg.get('max_regex_len', 120)} · 拦截词组 {pattern_total} 条"
        )
    if pid == "preset_and_redaction_guardrails":
        return (
            f"馆方电话 {len(cfg.get('official_phone_patterns') or ())} · "
            f"官方邮箱 {len(cfg.get('official_emails') or ())} · "
            f"个案词 {len(cfg.get('one_off_phrases') or ())} 条"
        )
    if pid == "article_cleaning_rules":
        return (
            f"噪音正则 {len(cfg.get('chrome_patterns') or ())} · "
            f"编校署名 {len(cfg.get('unambiguous_credit_roles') or ())} · "
            f"口语后缀 {len(cfg.get('casual_paren_fillers') or ())} 词"
        )
    if pid == "site_branding":
        return (
            f"站点：{cfg.get('site_name', '图书馆智能客服')} · "
            f"机构：{cfg.get('organization_name', '汕头大学图书馆')}"
        )
    pattern_count = sum(
        len(v)
        for k, v in cfg.items()
        if (k == "patterns" or str(k).endswith("_patterns")) and isinstance(v, (list, tuple))
    )
    if pattern_count:
        return f"{len(cfg)} 项配置 · {pattern_count} 条正则"
    return f"{len(cfg)} 项配置"


def render_admin_rag_page(
    inventory: RagDocumentInventory,
    *,
    active_tab: str = "all",
    query: str = "",
    notice: str = "",
    notice_kind: str = "info",
    rebuild_status: Any = None,
    filter_test_result: Mapping[str, Any] | None = None,
    filter_test_sample: str = "",
) -> str:
    """Render Reading Room HTML fragment for the unified 9-tab Knowledge & Rules Asset Library."""
    tab = active_tab if active_tab in VALID_RAG_TABS else "all"
    clean_query = str(query or "").strip()
    q_lower = clean_query.lower()

    tier2_filtered = [
        doc
        for doc in inventory.tier2_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    presets_filtered = [
        card
        for card in inventory.preset_cards
        if _matches_query(
            q_lower,
            card.title,
            card.preset_id,
            " ".join(card.aliases),
            card.applicability,
            card.body_text,
        )
    ]
    templates_filtered = [
        doc
        for doc in inventory.template_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.template_id,
            doc.slot,
            doc.description,
            doc.body,
        )
    ]
    filters_filtered = [
        doc
        for doc in inventory.filter_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.rule_id,
            doc.category,
            doc.reason,
            doc.notes,
            " ".join(doc.exact_tokens),
            " ".join(doc.patterns),
        )
    ]
    prompts_filtered = [
        doc
        for doc in inventory.prompt_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.prompt_id,
            doc.slot,
            doc.description,
            doc.body,
            doc.raw_markdown,
        )
    ]
    policies_filtered = [
        doc
        for doc in inventory.policy_cards
        if _matches_query(
            q_lower,
            doc.title,
            doc.policy_id,
            doc.slot,
            doc.description,
            doc.notes,
            doc.raw_markdown,
        )
    ]
    bg_filtered = [
        doc
        for doc in inventory.background_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.raw_markdown)
    ]
    staged_filtered = [
        doc for doc in inventory.staged_docs
        if _matches_query(q_lower, doc.title, doc.file_name, doc.source_url, doc.author)
    ]

    total_docs = (
        len(inventory.tier2_docs)
        + len(inventory.preset_cards)
        + len(inventory.template_cards)
        + len(inventory.filter_cards)
        + len(inventory.prompt_cards)
        + len(inventory.policy_cards)
        + len(inventory.background_docs)
        + len(inventory.staged_docs)
    )
    load_error_items: list[str] = []
    for err in inventory.template_load_errors:
        load_error_items.append(f"<li>固定模板 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.filter_load_errors:
        load_error_items.append(f"<li>过滤规则 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.prompt_load_errors:
        load_error_items.append(f"<li>LLM 提示词 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    for err in inventory.policy_load_errors:
        load_error_items.append(f"<li>策略规则 <code>{_esc(err.filename)}</code>：{_esc(err.error)}</li>")
    load_warn_banner = (
        '<div class="rag-load-warn" role="status">'
        "<strong>检测到部分资产文件解析异常（已自动隔离或回退默认配置，不影响线上服务）：</strong>"
        f'<ul class="rag-val-list">{"".join(load_error_items)}</ul>'
        "</div>"
        if load_error_items
        else ""
    )

    rebuild_state = str(getattr(rebuild_status, "state", "idle") or "idle")
    rebuild_bar_class = "rag-pipeline-bar"
    if rebuild_state == "running":
        rebuild_bar_class += " rag-pipeline-bar--running"
        pending_note = "（已排队下一轮）" if getattr(rebuild_status, "pending_rerun", False) else ""
        rebuild_text = f"向量索引后台重建中{pending_note}（触发源：{getattr(rebuild_status, 'trigger_reason', '') or '-'}）· 完成后自动热重载，刷新可查看最新块数。"
    elif rebuild_state == "succeeded":
        rebuild_bar_class += " rag-pipeline-bar--succeeded"
        rebuild_text = (
            f"向量索引已就绪 · 最近重建于 {getattr(rebuild_status, 'finished_at', '') or '-'}："
            f"{getattr(rebuild_status, 'doc_count', 0)} 篇 · {getattr(rebuild_status, 'chunk_count', 0)} 块"
            f"（耗时 {getattr(rebuild_status, 'duration_ms', 0)} ms）"
        )
    elif rebuild_state == "failed":
        rebuild_bar_class += " rag-pipeline-bar--failed"
        rebuild_text = f"最近一次向量索引重建失败：{getattr(rebuild_status, 'error_message', '') or '未知错误'}（线上检索仍保持旧索引可用）"
    else:
        rebuild_text = f"自动化分流管线就绪：分流或编辑 0. 向量库后自动后台重建并热重载；当前已索引 {inventory.index_chunk_count:,} 个向量块。"

    export_scope_by_tab = {
        "all": "all",
        "tier2": "corpus",
        "background": "corpus",
        "presets": "presets",
        "templates": "templates",
        "filters": "filters",
        "prompts": "prompts",
        "policies": "policies",
        "staged": "all",
    }
    export_scope = export_scope_by_tab.get(tab, "all")

    rebuild_action = (
        '<button class="button button--ghost" type="button" disabled>立即重建向量索引</button>'
        if rebuild_state == "running"
        else action_dialog(
            "rag-rebuild-index", "立即重建向量索引",
            '<form method="post" action="/dashboard/admin/rag/index/rebuild" class="rag-inline-form" '
            'data-pending-immediate="1" data-pending-title="正在重建向量索引" '
            'data-pending-desc="正在切分 0.* 语料并调用向量模型构建索引，完成后将自动热重载，请耐心等待…">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button class="button" type="submit">确认重建</button></form>',
        )
    )
    upload_action = action_dialog(
        "rag-upload", "上传或导入资产",
        '<form class="rag-upload-form" method="post" action="/dashboard/admin/rag/upload" enctype="multipart/form-data" '
        'data-pending-immediate="1" data-pending-title="正在上传并校验 Markdown 资产" '
        'data-pending-desc="正在解析、校验上传的 Markdown 或 ZIP 资产包并写入目标目录，请稍候…">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        '<div class="rag-upload-row">'
        '<input class="rag-file-input" type="file" name="files" accept=".md,.markdown,.zip,text/markdown,application/zip" multiple required aria-label="选择 Markdown 或 ZIP 文件">'
        '<select class="rag-layer-select" name="target_layer" aria-label="导入目标分类">'
        '<option value="staged" selected>上传至暂存区（默认，支持自动清洗与分流）</option>'
        '<option value="auto">智能识别导入（按 frontmatter / 前缀自动入 0./1./9./模板/过滤/提示词/策略，支持 .md 与 .zip）</option>'
        '<option value="tier2">直接导入 0. 向量检索文档（自动重建索引）</option>'
        '<option value="presets">直接导入 1. 固定答案卡片（确定性校验后热生效）</option>'
        '<option value="templates">直接导入固定回复模板（热生效）</option>'
        '<option value="filters">直接导入过滤规则（校验后热生效）</option>'
        '<option value="prompts">直接导入 LLM 提示词（热生效）</option>'
        '<option value="policies">直接导入策略规则（热生效）</option>'
        '<option value="background">直接导入 9. 背景参考资料</option>'
        "</select>"
        '<button class="button" type="submit">上传并处理</button>'
        "</div>"
        '<div class="rag-upload-options">'
        '<label class="rag-check-label">'
        '<input type="checkbox" name="clean_obsidian" value="1" checked>'
        "<span>暂存区自动清洗 Markdown 格式</span>"
        "</label>"
        "</div>"
        "</form>",
        title="上传或批量导入 Markdown 资产",
    )
    pipeline_bar = (
        f'<div class="{rebuild_bar_class}">'
        f'<span role="status">{_esc(rebuild_text)}</span>'
        '<div class="rag-pipeline-actions">'
        f"{upload_action}"
        f'<a class="button button--quiet" href="/dashboard/admin/rag/export?scope={_esc(export_scope)}" download>导出资产 (.zip)</a>'
        f"{rebuild_action}</div></div>"
    )

    def _tab_href(target_tab: str) -> str:
        qs = f"tab={target_tab}"
        if clean_query:
            qs += f"&q={quote(clean_query)}"
        return f"/dashboard/admin/rag?{qs}"

    tab_defs = (
        ("all", "全部资产", total_docs),
        ("tier2", "0. 向量检索", len(inventory.tier2_docs)),
        ("presets", "1. 标准卡片", len(inventory.preset_cards)),
        ("templates", "固定模板", len(inventory.template_cards)),
        ("filters", "过滤规则", len(inventory.filter_cards)),
        ("prompts", "LLM 提示词", len(inventory.prompt_cards)),
        ("policies", "策略规则", len(inventory.policy_cards)),
        ("background", "9. 背景资料", len(inventory.background_docs)),
        ("staged", "暂存文档", len(inventory.staged_docs)),
    )
    tabs_html = "".join(
        f'<a class="rag-tab" href="{_tab_href(t_key)}"'
        + (' aria-current="page"' if tab == t_key else "")
        + f">{_esc(t_label)} <span class=\"view-tab-count rag-tab-count\">{t_count}</span></a>"
        for t_key, t_label, t_count in tab_defs
    )

    search_hint = "搜索标题、文件名、来源或作者…" if tab == "staged" else "搜索标题、文件名、ID 或正文…"
    toolbar = (
        '<div class="rag-toolbar">'
        f'<nav class="view-tabs rag-tabs" aria-label="知识与规则资产分类筛选">{tabs_html}</nav>'
        '<form class="rag-search-form" method="get" action="/dashboard/admin/rag">'
        f'<input type="hidden" name="tab" value="{_esc(tab)}">'
        f'<input class="rag-search-input" type="search" name="q" value="{_esc(clean_query)}" placeholder="{search_hint}">'
        '<button class="button button--ghost" type="submit">筛选</button>'
        + (f'<a class="button button--ghost" href="/dashboard/admin/rag?tab={_esc(tab)}">清空</a>' if clean_query else "")
        + "</form>"
        "</div>"
    )

    sections: list[str] = []

    if tab in {"all", "tier2"}:
        rows: list[str] = []
        dynamic_tier2_count = sum(1 for doc in tier2_filtered if doc.is_dynamic)
        for doc in tier2_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            missing_url_note = "" if link_icon else '<span class="rag-inline-meta">未配置原文链接</span>'
            idx_badge = "已建索引" if doc.indexed else "待建索引"
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            err_badge = f'<span class="badge urgent">{_esc(doc.parse_error)}</span>' if doc.parse_error else ""
            writable = doc.is_dynamic or inventory.corpus_seeded
            dyn_check = (
                f'<input class="rag-batch-check" type="checkbox" form="rag-tier2-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
                if doc.is_dynamic
                else ""
            )
            edit_href = f'/dashboard/admin/rag/corpus/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            move_btn = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("转背景资料")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/corpus/move">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="background" '
                'data-pending-immediate="1" data-pending-title="正在转移至背景资料并重建向量索引" '
                'data-pending-desc="正在将所选 0.* 文档转移至 9. 背景参考资料并重建线上向量索引，请耐心等待…">'
                "<span>→ 9. 背景参考资料</span><small>移出向量库并自动重建索引</small>"
                "</button>"
                "</form>"
                "</details>"
                if writable
                else ""
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>' if writable else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete" '
                'data-pending-immediate="1" data-pending-title="正在移除文档并重建向量索引" '
                'data-pending-desc="正在删除所选 0.* 文档并重新构建线上向量索引，请耐心等待…">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除并重建索引</button>'
                "</form>"
                "</details>"
                if writable
                else ""
            )
            tags = (
                '<span class="rag-tier-tag rag-tier-tag--tier2">0. 向量库</span>'
                f"{dyn_pill}"
                f"{err_badge}"
            )
            previews = _render_previews(
                f"tier2-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href if writable else "",
                chunks=doc.chunks,
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">更新 {_esc(doc.updated_at)}</span>' if doc.updated_at else "")
                + f"{missing_url_note}"
                + f'<span class="rag-tab-count">{_esc(idx_badge)} · {len(doc.chunks)} 块 · {doc.char_count:,} 字</span>'
                + "</div>"
                '<div class="rag-row-actions">'
                f"{link_icon}"
                f"{previews}"
                f"{move_btn}"
                f"{edit_btn}"
                f"{dyn_delete}"
                "</div>"
                "</div>"
            )
            rows.append(_render_rag_row(doc.title, doc.file_name, row_body, tags, checkbox=dyn_check))
        tier2_batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-tier2-select-all">'
            f"<span>全选可操作 {dynamic_tier2_count} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details id="rag-tier2-move-batch-details" class="rag-promote-menu rag-batch-details">'
            '<summary>批量转背景资料<span class="rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button id="rag-tier2-move-batch-submit" class="rag-promote-option rag-batch-action-btn" '
            'type="submit" form="rag-tier2-batch-form" formaction="/dashboard/admin/rag/corpus/move-batch" '
            'name="target" value="background" '
            'data-pending-immediate="1" data-pending-title="正在批量转移至背景资料并重建索引" '
            'data-pending-desc="正在将所选 0.* 文档转移至 9. 背景参考资料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 9. 背景参考资料</span><small>批量移出向量库并合并重建索引</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-tier2-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-batch-selected-count"></span></summary>'
            '<form id="rag-tier2-batch-form" method="post" action="/dashboard/admin/rag/dynamic/delete-batch" '
            'data-pending-immediate="1" data-pending-title="正在批量移除文档并重建索引" '
            'data-pending-desc="正在移除所选 0.* 文档并重建线上向量索引，请耐心等待…">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-tier2-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除并重建索引</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if dynamic_tier2_count > 0
            else ""
        )
        body_html = (
            f'{tier2_batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 0. 向量检索文档。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-tier2-title" data-rag-batch-scope="tier2">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-tier2-title">0. 向量检索文档</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("tier2", "新建 0. 文档", f"/dashboard/admin/rag/corpus/edit?mode=create&prefix=0&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "presets"}:
        rows = []
        for card in presets_filtered:
            source_label = "动态热更" if card.source_kind == "dynamic" else "内置静态"
            err_badge = f'<span class="badge urgent">{_esc(card.parse_error)}</span>' if card.parse_error else ""
            edit_href = (
                f'/dashboard/admin/rag/presets/edit?preset_id={quote(card.preset_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = "" if card.parse_error else f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            deletable = (card.source_kind == "dynamic" or inventory.presets_seeded) and not card.parse_error
            preset_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/presets/delete" '
                'data-pending-immediate="1" data-pending-title="正在移除固定答案卡片" '
                'data-pending-desc="正在删除所选 1.* 卡片并热重载预设目录，请稍候…">'
                f'<input type="hidden" name="preset_id" value="{_esc(card.preset_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除并热重载</button>'
                "</form>"
                "</details>"
                if deletable
                else ""
            )
            alias_chips = "".join(
                f'<span class="rag-alias-chip">{_esc(alias)}</span>' for alias in card.aliases
            )
            tags = (
                '<span class="rag-tier-tag rag-tier-tag--preset">1. 固定卡片</span>'
                f"{err_badge}"
            )
            previews = _render_previews(
                f"presets-{len(rows)}", card.title,
                card.raw_markdown, "" if card.parse_error else edit_href,
                meta=f"只读预览 · {source_label} · {len(card.raw_markdown.encode('utf-8')):,} 字节",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(card.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(card.preset_id)}">{_esc(card.preset_id)}</code>'
                f'<code class="rag-file-code" title="{_esc(card.file_name)}">{_esc(card.file_name)}</code>'
                + f'<span class="rag-tab-count">{_esc(source_label)} · {len(card.aliases)} 个别名 · {card.char_count:,} 字</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}"
                f"{preset_delete}"
                "</div>"
                "</div>"
                + (f'<div class="rag-alias-row" aria-label="触发别名">{alias_chips}</div>' if alias_chips else "")
            )
            rows.append(_render_rag_row(card.title, card.preset_id, row_body, tags))
        body_html = f'<div class="rag-doc-list">{"".join(rows)}</div>' if rows else '<p class="rag-empty">没有匹配的 1. 固定答案卡片。</p>'
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-presets-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-presets-title">1. 标准答案卡片</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("presets", "新建 1. 卡片", f"/dashboard/admin/rag/presets/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "templates"}:
        rows = []
        for doc in templates_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义模板（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--template">系统必选槽位</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            body_bytes = len(doc.body.encode("utf-8"))
            edit_href = (
                f'/dashboard/admin/rag/templates/edit?template_id={quote(doc.template_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-template-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/templates/edit">'
                    f'<input type="hidden" name="template_id" value="{_esc(doc.template_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认模板：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/templates/edit">'
                f'<input type="hidden" name="template_id" value="{_esc(doc.template_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_custom
                else ""
            )
            preview_flat = " ".join((doc.body or "").split())
            desc_span = (
                f'<span class="rag-inline-meta">{_esc(doc.description)}</span>'
                if doc.description
                else ""
            )
            tags = (
                f"{kind_tag}{mod_badge}{disabled_badge}"
            )
            previews = _render_previews(
                f"templates-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {body_bytes:,} B",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.template_id)}">{_esc(doc.template_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">{body_bytes:,} / {template_body_byte_limit(doc.template_id)} B</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_flat)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.template_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的固定回复模板。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-templates-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-templates-title">固定回复模板</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("templates", "新建自定义模板", f"/dashboard/admin/rag/templates/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "filters"}:
        rows = []
        for doc in filters_filtered:
            cat_label, cat_cls = _FILTER_CATEGORY_META.get(doc.category, (doc.category, "muted"))
            state_badge = (
                '<span class="badge good">已启用</span>'
                if doc.enabled
                else '<span class="badge muted">已停用</span>'
            )
            edit_href = (
                f'/dashboard/admin/rag/filters/edit?rule_id={quote(doc.rule_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            toggle_label = "停用" if doc.enabled else "启用"
            is_builtin = doc.rule_id in REQUIRED_SYSTEM_FILTER_RULE_IDS
            reset_button = (
                '<button class="button button--quiet" type="submit" name="action" value="reset">恢复默认</button>'
                if is_builtin or doc.rule_id in inventory.seed_filter_ids
                else ""
            )
            config_action = action_dialog(
                f"rag-filter-config-{len(rows)}", "配置",
                '<form method="post" action="/dashboard/admin/rag/filters/edit" class="rag-panel-actions">'
                f'<input type="hidden" name="rule_id" value="{_esc(doc.rule_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                f'<button class="button" type="submit" name="action" value="toggle">{toggle_label}</button>'
                f"{reset_button}</form>",
                title=f"配置过滤规则：{doc.title}",
                icon_svg=_ICONS["配置"],
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/filters/edit">'
                f'<input type="hidden" name="rule_id" value="{_esc(doc.rule_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if not is_builtin
                else ""
            )
            if doc.category == "same_case_fallback":
                clause_summary = (
                    f"强续接 {len(doc.strong_markers)} · 通用开头 {len(doc.generic_openers)} · "
                    f"新话题 {len(doc.new_topic_patterns)} · 停用词 {len(doc.bigram_stopwords)}"
                )
            else:
                clause_bits = []
                if doc.exact_tokens:
                    clause_bits.append(f"精确词 {len(doc.exact_tokens)}")
                if doc.patterns:
                    clause_bits.append(f"正则 {len(doc.patterns)}")
                if doc.exclude_patterns:
                    clause_bits.append(f"排除 {len(doc.exclude_patterns)}")
                if doc.override_patterns:
                    clause_bits.append(f"强覆盖 {len(doc.override_patterns)}")
                clause_summary = " · ".join(clause_bits) or "无匹配项"
            notes_html = f'<p class="rag-preview-text">{_esc(doc.notes)}</p>' if doc.notes else ""
            tags = (
                f'<span class="rag-tier-tag rag-tier-tag--filter">P{doc.priority}</span>'
                f'<span class="badge {cat_cls}">{_esc(cat_label)}</span>'
                f"{state_badge}"
            )
            previews = _render_previews(
                f"filters-{len(rows)}", doc.title,
                doc.raw_markdown or render_filter_rule_markdown(doc), edit_href,
                meta=f"分类：{doc.category} · 优先级 P{doc.priority}",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.rule_id)}">{_esc(doc.rule_id)}</code>'
                f'<code class="rag-file-code" title="reason: {_esc(doc.reason)}">{_esc(doc.reason)}</code>'
                + f'<span class="rag-tab-count">{_esc(clause_summary)}</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{config_action}{delete_form}"
                "</div>"
                "</div>"
                f"{notes_html}"
            )
            rows.append(_render_rag_row(doc.title, doc.rule_id, row_body, tags))
        tester_action = action_dialog(
            "rag-filter-test", "试测分流",
            _render_filter_tester_panel(
                sample_text=filter_test_sample,
                test_result=filter_test_result,
                return_tab=tab,
            ),
            opened=filter_test_result is not None,
        )
        list_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的过滤规则。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-filters-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-filters-title">消息过滤与安全分流规则</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            f"{tester_action}"
            + _render_create_action("filters", "新建过滤规则", f"/dashboard/admin/rag/filters/edit?mode=create&tab={tab}")
            + f"</div></div>{list_html}</section>"
        )

    if tab in {"all", "prompts"}:
        rows = []
        for doc in prompts_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义提示词（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--prompt">系统必需提示词</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            body_chars = len(doc.body)
            edit_href = (
                f'/dashboard/admin/rag/prompts/edit?prompt_id={quote(doc.prompt_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-prompt-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
                    f'<input type="hidden" name="prompt_id" value="{_esc(doc.prompt_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认提示词：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
                f'<input type="hidden" name="prompt_id" value="{_esc(doc.prompt_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_custom
                else ""
            )
            preview_flat = " ".join((doc.body or "").split())
            desc_span = (
                f'<span class="rag-inline-meta">{_esc(doc.description)}</span>'
                if doc.description
                else ""
            )
            tags = (
                f"{kind_tag}{mod_badge}{disabled_badge}"
            )
            previews = _render_previews(
                f"prompts-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {body_chars:,} 字",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.prompt_id)}">{_esc(doc.prompt_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">槽位 { _esc(doc.slot) } · {body_chars:,} 字</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_flat)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.prompt_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 LLM 提示词。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-prompts-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-prompts-title">LLM 提示词</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            f'<a class="button button--secondary" href="/dashboard/admin/rag/prompts/edit?prompt_id={BASE_CONTEXT_FILENAME}&amp;tab={_esc(tab)}" data-rag-edit aria-haspopup="dialog">馆内常识（BASE.md）</a>'
            + _render_create_action("prompts", "新建提示词", f"/dashboard/admin/rag/prompts/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "policies"}:
        rows = []
        for doc in policies_filtered:
            kind_tag = (
                '<span class="rag-tier-tag rag-tier-tag--preset">自定义策略（仅供参考）</span>'
                if doc.is_custom
                else '<span class="rag-tier-tag rag-tier-tag--policy">系统必需策略</span>'
            )
            mod_badge = (
                '<span class="badge ochre">已修改</span>'
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            disabled_badge = '<span class="badge muted">已停用</span>' if not doc.enabled else ""
            summary_text = _summarize_policy_doc(doc)
            edit_href = (
                f'/dashboard/admin/rag/policies/edit?policy_id={quote(doc.policy_id, safe="")}&tab={_esc(tab)}'
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>'
            reset_form = (
                action_dialog(
                    f"rag-policy-reset-{len(rows)}", "恢复默认",
                    '<form method="post" action="/dashboard/admin/rag/policies/edit">'
                    f'<input type="hidden" name="policy_id" value="{_esc(doc.policy_id)}">'
                    f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                    '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
                    "</form>",
                    title=f"恢复默认策略：{doc.title}",
                    icon_svg=_ICONS["恢复默认"],
                )
                if (not doc.is_custom and doc.is_modified_from_default)
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/policies/edit">'
                f'<input type="hidden" name="policy_id" value="{_esc(doc.policy_id)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<input type="hidden" name="action" value="delete">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if doc.is_custom
                else ""
            )
            desc_span = (
                f'<span class="rag-inline-meta">{_esc(doc.description)}</span>'
                if doc.description
                else ""
            )
            preview_text = " ".join((doc.notes or summary_text).split())
            tags = (
                f"{kind_tag}{mod_badge}{disabled_badge}"
            )
            previews = _render_previews(
                f"policies-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href,
                meta=f"槽位：{doc.slot} · {summary_text}",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.policy_id)}">{_esc(doc.policy_id)}</code>'
                f"{desc_span}"
                + f'<span class="rag-tab-count">{_esc(summary_text)}</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{previews}"
                f"{edit_btn}{reset_form}{delete_form}"
                "</div>"
                "</div>"
                f'<p class="rag-preview-text">{_esc(preview_text)}</p>'
            )
            rows.append(_render_rag_row(doc.title, doc.policy_id, row_body, tags))
        body_html = (
            f'<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的策略规则。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-policies-title">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-policies-title">策略规则与站点品牌</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("policies", "新建策略", f"/dashboard/admin/rag/policies/edit?mode=create&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "background"}:
        rows = []
        dynamic_bg_count = sum(1 for doc in bg_filtered if doc.is_dynamic)
        for doc in bg_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            dyn_pill = '<span class="rag-dynamic-pill">动态入库</span>' if doc.is_dynamic else ""
            err_badge = f'<span class="badge urgent">{_esc(doc.parse_error)}</span>' if doc.parse_error else ""
            writable = doc.is_dynamic or inventory.corpus_seeded
            dyn_check = (
                f'<input class="rag-batch-check" type="checkbox" form="rag-background-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
                if doc.is_dynamic
                else ""
            )
            edit_href = f'/dashboard/admin/rag/corpus/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            move_btn = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("转向量检索")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/corpus/move">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="tier2" '
                'data-pending-immediate="1" data-pending-title="正在转移至向量检索并重建索引" '
                'data-pending-desc="正在将所选 9.* 文档转移至 0. 向量检索语料并重建线上向量索引，请耐心等待…">'
                "<span>→ 0. 向量检索文档</span><small>纳入向量库并自动重建索引</small>"
                "</button>"
                "</form>"
                "</details>"
                if (writable and not doc.parse_error)
                else ""
            )
            edit_btn = f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" aria-label="编辑" title="编辑">{_ICONS["编辑"]}</a>' if writable else ""
            dyn_delete = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/dynamic/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
                if writable
                else ""
            )
            tags = (
                '<span class="rag-tier-tag">9. 背景资料</span>'
                f"{dyn_pill}"
                f"{err_badge}"
            )
            previews = _render_previews(
                f"background-{len(rows)}", doc.title,
                doc.raw_markdown, edit_href if writable else "",
            )
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + f'<span class="rag-tab-count">不入向量库 · {doc.char_count:,} 字</span>'
                "</div>"
                '<div class="rag-row-actions">'
                f"{link_icon}"
                f"{previews}"
                f"{move_btn}"
                f"{edit_btn}"
                f"{dyn_delete}"
                "</div>"
                "</div>"
            )
            rows.append(_render_rag_row(doc.title, doc.file_name, row_body, tags, checkbox=dyn_check))
        bg_batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-background-select-all">'
            f"<span>全选可操作 {dynamic_bg_count} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details id="rag-background-move-batch-details" class="rag-promote-menu rag-batch-details">'
            '<summary>批量转向量检索<span class="rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button id="rag-background-move-batch-submit" class="rag-promote-option rag-batch-action-btn" '
            'type="submit" form="rag-background-batch-form" formaction="/dashboard/admin/rag/corpus/move-batch" '
            'name="target" value="tier2" '
            'data-pending-immediate="1" data-pending-title="正在批量转移至向量检索并重建索引" '
            'data-pending-desc="正在将所选 9.* 文档转移至 0. 向量检索语料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 0. 向量检索文档</span><small>批量纳入向量库并合并重建索引</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-background-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-batch-selected-count"></span></summary>'
            '<form id="rag-background-batch-form" method="post" action="/dashboard/admin/rag/dynamic/delete-batch">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-background-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if dynamic_bg_count > 0
            else ""
        )
        body_html = (
            f'{bg_batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">没有匹配的 9. 背景资料。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-bg-title" data-rag-batch-scope="background">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-bg-title">9. 背景参考资料</h2>'
            "</div>"
            '<div class="rag-panel-actions">'
            + _render_create_action("background", "新建 9. 背景", f"/dashboard/admin/rag/corpus/edit?mode=create&prefix=9&tab={tab}")
            + f"</div></div>{body_html}</section>"
        )

    if tab in {"all", "staged"}:
        rows = []
        for doc in staged_filtered:
            link_icon = _render_source_link_icon(doc.source_url)
            origin_label = _ORIGIN_LABELS.get(doc.origin_source, doc.origin_source or "暂存")
            size_label = f"{doc.byte_size:,} 字节" if doc.char_count is None else f"{doc.char_count:,} 字"
            empty_suffix = " · 纯图/空正文" if doc.empty_content else ""
            promote_menu = (
                '<details class="rag-promote-menu">'
                f'{_menu_trigger("分流")}'
                '<form class="rag-promote-popover" method="post" action="/dashboard/admin/rag/staged/promote">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="rag-promote-option" type="submit" name="target" value="tier2" '
                'data-pending-immediate="1" data-pending-title="正在晋升至向量库并重建索引" '
                'data-pending-desc="正在将文档入库至 0.* 语料并重建线上向量索引，通常需要数秒至数十秒，请耐心等待…">'
                "<span>→ 0. 向量检索文档</span><small>入动态 0. 语料并自动重建索引</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="preset" '
                'data-pending-immediate="1" data-pending-title="正在调用 AI 生成标准模板草稿" '
                'data-pending-desc="正在解析文档并调用模型生成 1.* 待审核模板草稿，通常需要数秒，请稍候…">'
                "<span>→ 1. 固定答案卡片</span><small>自动生成标准模板待审核草稿</small>"
                "</button>"
                '<button class="rag-promote-option" type="submit" name="target" value="background" '
                'data-pending-title="正在归档至背景参考资料">'
                "<span>→ 9. 背景参考资料</span><small>归档参考，不入向量库</small>"
                "</button>"
                "</form>"
                "</details>"
                if not doc.empty_content
                else ""
            )
            delete_form = (
                '<details class="rag-delete-confirm">'
                f'{_menu_trigger("移除")}'
                '<form method="post" action="/dashboard/admin/rag/staged/delete">'
                f'<input type="hidden" name="filename" value="{_esc(doc.file_name)}">'
                f'<input type="hidden" name="tab" value="{_esc(tab)}">'
                '<button class="button button--danger button--xs" type="submit">确认移除</button>'
                "</form>"
                "</details>"
            )
            edit_href = f'/dashboard/admin/rag/staged/edit?filename={quote(doc.file_name, safe="")}&tab={_esc(tab)}'
            detail_link = (
                f'<a class="button button--quiet" href="{edit_href}" data-rag-edit aria-haspopup="dialog" '
                f'aria-label="编辑此文档" title="查看或编辑暂存 Markdown">{_ICONS["编辑"]}</a>'
            )
            check = (
                '<input class="rag-staged-check rag-batch-check" type="checkbox" form="rag-staged-batch-form" '
                f'name="filename" value="{_esc(doc.file_name)}" aria-label="选择 {_esc(doc.title)}">'
            )
            tags = '<span class="rag-tier-tag rag-tier-tag--staged">暂存文档</span>'
            row_body = (
                '<div class="rag-doc-head">'
                '<div class="rag-doc-title-group">'
                f'<h3 class="rag-doc-title">{_esc(doc.title)}</h3>'
                f'<code class="rag-file-code" title="{_esc(doc.file_name)}">{_esc(doc.file_name)}</code>'
                + (f'<span class="rag-inline-meta">{_esc(doc.published)}</span>' if doc.published else "")
                + (f'<span class="rag-inline-meta">{_esc(doc.author)}</span>' if doc.author else "")
                + f'<span class="rag-tab-count">{_esc(origin_label)} · {size_label}{_esc(empty_suffix)}</span>'
                + "</div>"
                '<div class="rag-row-actions">'
                f"{link_icon}"
                f"{detail_link}"
                f"{promote_menu}"
                f"{delete_form}"
                "</div>"
                "</div>"
            )
            rows.append(_render_rag_row(doc.title, doc.file_name, row_body, tags, checkbox=check))
        batch_bar = (
            '<div class="rag-batch-bar">'
            '<label class="rag-check-label">'
            '<input type="checkbox" class="rag-batch-select-all" id="rag-staged-select-all">'
            f"<span>全选当前 {len(rows)} 篇</span>"
            "</label>"
            '<div class="rag-batch-actions">'
            '<details class="rag-promote-menu rag-batch-details">'
            '<summary>批量分流<span class="rag-staged-selected-count rag-batch-selected-count"></span> ▾</summary>'
            '<div class="rag-promote-popover">'
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="tier2" '
            'data-pending-immediate="1" data-pending-title="正在批量晋升并重建向量索引" '
            'data-pending-desc="正在将选中文档入库至 0.* 语料并合并重建线上向量索引，请耐心等待…">'
            "<span>→ 0. 向量检索文档</span><small>合并一次后台重建索引并热重载</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="preset" '
            'data-pending-immediate="1" data-pending-title="正在批量调用 AI 生成模板草稿" '
            'data-pending-desc="正在逐篇分析选中文档并生成 1.* 待审核草稿，请耐心等待…">'
            "<span>→ 1. 固定答案卡片</span><small>逐篇生成标准模板待审核草稿</small>"
            "</button>"
            '<button class="rag-promote-option rag-batch-action-btn" type="submit" form="rag-staged-batch-form" formaction="/dashboard/admin/rag/staged/promote-batch" name="target" value="background" '
            'data-pending-title="正在批量归档至背景参考资料">'
            "<span>→ 9. 背景参考资料</span><small>批量归档背景资料，不入向量库</small>"
            "</button>"
            "</div>"
            "</details>"
            '<details id="rag-staged-batch-details" class="rag-delete-confirm rag-batch-details">'
            '<summary>批量移除<span class="rag-staged-selected-count rag-batch-selected-count"></span></summary>'
            '<form id="rag-staged-batch-form" method="post" action="/dashboard/admin/rag/staged/delete-batch">'
            f'<input type="hidden" name="tab" value="{_esc(tab)}">'
            '<button id="rag-staged-batch-submit" class="button button--danger button--xs rag-batch-action-btn" type="submit">确认批量移除</button>'
            "</form>"
            "</details>"
            "</div>"
            "</div>"
            if rows
            else ""
        )
        body_html = (
            f'{batch_bar}<div class="rag-doc-list">{"".join(rows)}</div>'
            if rows
            else '<p class="rag-empty">暂存区暂无文档，可通过「上传或导入资产」添加 .md 文件。</p>'
        )
        sections.append(
            '<section class="panel panel--span-12" aria-labelledby="rag-staged-title" data-rag-batch-scope="staged">'
            '<div class="panel-head">'
            "<div>"
            '<h2 id="rag-staged-title">暂存文档</h2>'
            "</div>"
            "</div>"
            f"{body_html}"
            "</section>"
        )

    notice_html = _render_notice(notice, notice_kind)
    return (
        notice_html
        + load_warn_banner
        + pipeline_bar
        + toolbar
        + '<template id="rag-edit-dialog"><dialog class="action-dialog" data-edit-dialog aria-labelledby="rag-edit-heading">'
        '<div class="action-dialog-head"><h2 id="rag-edit-heading">编辑文档</h2>'
        '<button type="button" class="button button--quiet" data-action-close aria-label="关闭" title="关闭">'
        f'{_ICONS["关闭"]}</button></div>'
        '<div class="panel-note" role="status" data-editor-status></div>'
        '<div data-rag-inline-editor></div></dialog></template>'
        + f'<div class="dashboard-grid">{"".join(sections)}</div>'
    )


def _render_markdown_edit_conflict(
    asset_id: str, tab: str, editor: str, *, id_field: str = "filename"
) -> tuple[str, str]:
    notice = render_notice_html(
        "保存冲突。文档已更新、移除，或此页面缺少版本。请打开最新版本，合并本页修改后再保存。",
        "error",
    )
    href = f"/dashboard/admin/rag/{editor}/edit?{id_field}={quote(asset_id, safe='')}&tab={tab}"
    reopen = (
        f'<a class="button button--primary" href="{_esc(href)}" target="_blank" rel="noopener">'
        '在新标签页打开最新版本</a>'
    )
    return notice, reopen


def _render_asset_save_error() -> str:
    return render_notice_html("无法确认保存结果。草稿已保留，请先打开最新版本核对保存状态。", "error")


def render_staged_markdown_editor_page(
    *,
    filename: str,
    markdown_content: str,
    return_tab: str = "staged",
    validation: StagedMarkdownValidation | None = None,
    attempted_save: bool = False,
    revision: str = "",
    edit_conflict: bool = False,
) -> str:
    """Render admin editor for a staged `.md` document with format validation before save."""
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "staged"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>格式建议（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"标题：{validation.title}",
                f"模拟切块：{len(validation.preview_chunks)} 块",
                f"正文：{validation.char_count:,} 字",
                f"大小：{validation.byte_size:,} 字节",
            ]
            if validation.published:
                meta_bits.append(f"发布日期：{validation.published}")
            if validation.source:
                meta_bits.append("已配置原文链接")
            modal_details = [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="success" '
                'data-feedback-title="格式校验通过" '
                f'data-feedback-message="{_esc("格式校验通过，确认无误后可点击「确认保存」（" + " · ".join(meta_bits) + "）")}"'
                f"{details_attr}>"
                '<p class="rag-val-title">格式校验通过，确认无误后可点击“确认保存”</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "格式校验未通过，未保存更改" if attempted_save else "格式校验未通过"
            if _STAGED_ARCHIVE_FULL in validation.errors:
                heading = "暂存目录已满，未保存更改"
            modal_details = list(validation.errors) + [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="error" '
                f'data-feedback-title="{_esc(heading)}" '
                'data-feedback-message="请根据以下校验错误修改 Markdown 内容后重试。"'
                f"{details_attr}>"
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    if validation is not None and validation.ok:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="save">确认保存</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            '<button class="button button--secondary" type="submit" name="action" value="save">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    preview_chunks = validation.preview_chunks if validation is not None else ()
    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(filename, safe_tab, "staged")
    elif validation is None and not attempted_save:
        try:
            meta, body = split_frontmatter(markdown_content)
            preview_chunks = _preview_chunks_for_markdown(
                body,
                doc_title=str(meta.get("title") or Path(filename).stem),
                file_name=filename,
                source_url=str(meta.get("source") or ""),
            )
        except _FILE_PARSE_ERRORS as exc:
            validation_html = render_notice_html(_describe_file_parse_error(exc), "error")

    preview_section = ""
    if preview_chunks:
        preview_section = (
            '<section class="panel panel--span-12" aria-labelledby="rag-editor-preview-title">'
            '<div class="panel-head">'
            "<div>"
            f'<h2 id="rag-editor-preview-title">模拟切块预览（{len(preview_chunks)} 张）</h2>'
            '<p class="panel-note">基于当前编辑器内容实时模拟切分，保存前可确认章节与分块效果。</p>'
            "</div>"
            "</div>"
            f"{_render_chunk_cards(preview_chunks)}"
            "</section>"
        )

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回 RAG 文档库</a>'
        f'<code class="rag-file-code" title="{_esc(filename)}">{_esc(filename)}</code>'
        "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">保存前强制校验：首行须为 YAML Frontmatter（<code>--- ... ---</code>）且含非空 <code>title</code>；<code>source</code> 若填写须为合法 http/https 链接；正文非空、代码块围栏闭合且总大小 ≤ 512 KiB。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/staged/edit">'
        f'<input type="hidden" name="filename" value="{_esc(filename)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="Markdown 正文内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel + preview_section, title="编辑暂存 Markdown", back_href=back_href)


def render_preset_markdown_editor_page(
    *,
    preset: PresetDocument | None = None,
    markdown_content: str,
    return_tab: str = "presets",
    validation: PresetMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for creating or editing a `1.` fixed-answer preset card."""
    is_create = create_mode or (preset is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "presets"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    if is_create:
        file_name = "新建 1.*.md"
        source_label = "确定性校验通过后直接写入动态预设并热重载"
        heading_title = "新建标准答案卡片（1.*）"
        preset_id_val = ""
    elif preset is not None:
        file_name = preset.source_path.name if preset.source_path is not None else f"1. {preset.title}.md"
        source_label = "动态热更" if preset.is_dynamic else "内置静态（保存后将以动态覆盖热重载）"
        heading_title = f"编辑固定答案卡片：{preset.title}"
        preset_id_val = preset.preset_id
    else:
        file_name = preset_id_val = asset_id
        source_label = ""
        heading_title = "编辑固定答案卡片"

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>格式建议（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"ID：{validation.preset_id}",
                f"标题：{validation.title}",
                f"触发别名：{len(validation.aliases)} 个",
                f"正文：{validation.char_count:,} 字（{validation.body_bytes:,} B）",
                f"文件大小：{validation.byte_size:,} 字节",
            ]
            alias_preview = ""
            if validation.aliases:
                chips = "".join(
                    f'<span class="rag-alias-chip">{_esc(alias)}</span>' for alias in validation.aliases
                )
                alias_preview = f'<div class="rag-alias-row" aria-label="校验通过的触发别名">{chips}</div>'
            modal_details = [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="success" '
                'data-feedback-title="Markdown 校验通过" '
                f'data-feedback-message="{_esc("Markdown 与 Frontmatter 校验通过，确认无误后可点击「确认保存」（" + " · ".join(meta_bits) + "）")}"'
                f"{details_attr}>"
                '<p class="rag-val-title">Markdown 与 Frontmatter 校验通过，确认无误后可点击“确认保存”</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{alias_preview}"
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "Markdown 格式校验未通过，未保存更改" if attempted_save else "Markdown 格式校验未通过"
            modal_details = list(validation.errors) + [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="error" '
                f'data-feedback-title="{_esc(heading)}" '
                'data-feedback-message="请根据以下校验错误修改固定答案卡片内容后重试。"'
                f"{details_attr}>"
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    submit_primary_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    submit_secondary_label = "校验并新建" if is_create else "校验并保存"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{submit_primary_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">{submit_secondary_label}</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            preset_id_val, safe_tab, "presets", id_field="preset_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    id_badge = (
        f'<code class="rag-file-code" title="{_esc(preset_id_val)}">{_esc(preset_id_val)}</code>'
        if preset_id_val
        else ""
    )
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回固定答案卡片</a>'
        f"{id_badge}"
        f'<code class="rag-file-code" title="{_esc(file_name)}">{_esc(file_name)}</code>'
        f'<span class="rag-tab-count">{_esc(source_label)}</span>'
        "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">保存前强制校验：首行须为 YAML Frontmatter（<code>--- ... ---</code>），包含合法 <code>id</code>、单行 <code>title</code>、无冲突且非单字的 <code>aliases</code> 列表与清晰 <code>applicability</code>；保存时同步执行隐私脱敏（含一次性个案措辞）与 1800 UTF-8 字节上限检查。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/presets/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="preset_id" value="{_esc(preset_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-preset-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="固定答案卡片 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading_title, back_href=back_href)


def render_corpus_markdown_editor_page(
    *,
    filename: str = "",
    prefix: str = "0",
    markdown_content: str,
    return_tab: str = "tier2",
    validation: StagedMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    default_source_url: str = "",
    revision: str = "",
    edit_conflict: bool = False,
) -> str:
    """Render admin editor for creating or editing a `0.` (Tier 2) or `9.` (Background) corpus doc."""
    is_create = bool(create_mode or not filename)
    norm_prefix = "9" if str(prefix or "").strip().startswith("9") or filename.startswith("9.") else "0"
    if is_create and not markdown_content.strip():
        markdown_content = default_corpus_starter_markdown(
            norm_prefix,
            default_source_url=default_source_url or "https://www.lib.stu.edu.cn/",
        )
    default_tab = "background" if norm_prefix == "9" else "tier2"
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else default_tab
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    is_tier2 = norm_prefix == "0"

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>格式建议（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"标题：{validation.title}",
                f"正文：{validation.char_count:,} 字",
                f"大小：{validation.byte_size:,} 字节",
            ]
            if is_tier2:
                meta_bits.insert(1, f"模拟切块：{len(validation.preview_chunks)} 块")
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">格式校验通过，确认无误后可点击保存</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "格式校验未通过，未保存更改" if attempted_save else "格式校验未通过"
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    pending_attrs = (
        ' data-pending-immediate="1" data-pending-title="正在保存文档并重建向量索引" '
        'data-pending-desc="正在写入 0.* 语料并触发后台向量索引重建与热重载，请稍候…"'
        if is_tier2
        else ""
    )
    save_label = (
        ("确认新建并重建索引" if is_tier2 else "确认新建背景资料")
        if is_create
        else ("确认保存并重建索引" if is_tier2 else "确认保存背景资料")
    )
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}"{pending_attrs}>{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}"{pending_attrs}>{save_label}</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(filename, safe_tab, "corpus")

    create_fields_html = ""
    if is_create:
        sel0 = " selected" if norm_prefix == "0" else ""
        sel9 = " selected" if norm_prefix == "9" else ""
        create_fields_html = (
            '<div class="rag-editor-meta-row">'
            '<label class="rag-editor-field">文档类型前缀'
            '<select name="prefix" aria-label="语料前缀">'
            f'<option value="0"{sel0}>0. 向量检索语料（保存后自动重建索引）</option>'
            f'<option value="9"{sel9}>9. 背景参考资料（不入向量库）</option>'
            "</select>"
            "</label>"
            '<label class="rag-editor-field">自定义文件名（选填，留空则由前缀 + 标题自动生成）'
            f'<input type="text" name="filename" value="{_esc(filename)}" placeholder="例如：0. 馆际互借指南.md">'
            "</label>"
            "</div>"
        )
    else:
        create_fields_html = (
            f'<input type="hidden" name="prefix" value="{_esc(norm_prefix)}">'
            f'<input type="hidden" name="filename" value="{_esc(filename)}">'
            f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        )

    preview_section = ""
    if is_tier2 and validation is not None and validation.preview_chunks:
        preview_section = (
            '<section class="panel panel--span-12" aria-labelledby="rag-corpus-preview-title">'
            '<div class="panel-head">'
            "<div>"
            f'<h2 id="rag-corpus-preview-title">模拟切块预览（{len(validation.preview_chunks)} 张）</h2>'
            '<p class="panel-note">基于当前编辑内容实时模拟分块，保存后将触发后台向量索引重建。</p>'
            "</div>"
            "</div>"
            f"{_render_chunk_cards(validation.preview_chunks)}"
            "</section>"
        )

    heading = (
        ("新建 0. 向量检索文档" if is_tier2 else "新建 9. 背景参考资料")
        if is_create
        else f"编辑语料文档：{filename}"
    )
    textarea_id = f"rag-corpus-md-editor-{norm_prefix}" if is_create else "rag-corpus-md-editor"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回知识与规则库</a>'
        + (f'<code class="rag-file-code" title="{_esc(filename)}">{_esc(filename)}</code>' if filename else "")
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">首行须为 YAML Frontmatter（<code>--- ... ---</code>）且含非空 <code>title</code>；正文非空、禁止危险 HTML 标签；保存 <code>0.*</code> 文档后自动重建并热重载线上向量索引。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/corpus/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f"{create_fields_html}"
        f'<textarea id="{textarea_id}" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="语料 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel + preview_section, title=heading, back_href=back_href)


def render_template_markdown_editor_page(
    *,
    template: TemplateDocument | None = None,
    markdown_content: str,
    return_tab: str = "templates",
    validation: TemplateMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a system or custom fixed-reply template (`templates/*.md`)."""
    is_create = create_mode or (template is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "templates"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    tpl_id = "" if is_create else (template.template_id if template is not None else asset_id)
    is_system = not is_create and template is not None and not template.is_custom
    body_limit = template_body_byte_limit(tpl_id)

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>提示（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"ID：{validation.template_id}",
                f"标题：{validation.title}",
                f"槽位：{validation.slot}",
                f"正文大小：{validation.body_utf8_bytes:,} / {body_limit} UTF-8 B",
            ]
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">固定模板校验通过，确认无误后可点击保存</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "固定模板校验未通过，未保存更改" if attempted_save else "固定模板校验未通过"
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验模板</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            tpl_id, safe_tab, "templates", id_field="template_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and template is not None and template.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-template-reset", "恢复系统默认文案",
            '<form method="post" action="/dashboard/admin/rag/templates/edit">'
            f'<input type="hidden" name="template_id" value="{_esc(tpl_id)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--template">系统必选槽位（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义固定模板（不会自动发送）</span>'
    )
    title = template.title if template is not None else tpl_id
    heading = "新建自定义固定模板" if is_create else f"编辑固定模板：{title}"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回固定回复模板</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(tpl_id)}">{_esc(tpl_id)}</code>' if tpl_id else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">首行须为 YAML Frontmatter（包含 <code>id</code>、<code>title</code>、<code>slot</code>、<code>enabled</code>）；正文须非空、禁止危险 HTML 标签且不超过 {body_limit} UTF-8 字节。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/templates/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="template_id" value="{_esc(tpl_id)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-template-md-editor" class="rag-editor-textarea" name="markdown_content" rows="20" spellcheck="false" required aria-label="固定模板 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)


def render_filter_rule_editor_page(
    *,
    rule: FilterRuleDocument | None = None,
    markdown_content: str,
    return_tab: str = "filters",
    validation: FilterRuleValidation | None = None,
    regression_error: str = "",
    attempted_save: bool = False,
    create_mode: bool = False,
    is_seed_rule: bool = False,
    test_sample: str = "",
    test_result: Mapping[str, Any] | None = None,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a filter rule (`filters/*.md`) with draft live tester and regression gate."""
    is_create = create_mode or (rule is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "filters"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    rule_id_val = "" if is_create else (rule.rule_id if rule is not None else asset_id)

    has_regression_failures = bool(validation is not None and validation.regression_failures)
    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>提示（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok and not regression_error:
            meta_bits = [
                f"ID：{validation.rule_id}",
                f"分类：{validation.category}",
                f"原因码：{validation.reason}",
                f"优先级：P{validation.priority}",
                f"状态：{'启用' if validation.enabled else '停用'}",
            ]
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">过滤规则语法、ReDoS 安全与回归校验通过</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items_list: list[str] = []
            if regression_error:
                err_items_list.append(f"<li>{_esc(regression_error)}</li>")
            elif validation.regression_failures:
                for item in validation.regression_failures:
                    cid = str(item.get("case_id") or "-")
                    q = str(item.get("question") or "")
                    reason = str(item.get("reason") or "与基线评测用例冲突")
                    err_items_list.append(
                        f"<li><code>{_esc(cid)}</code>「{_esc(q)}」：{_esc(reason)}</li>"
                    )
            else:
                for err in validation.errors:
                    err_items_list.append(f"<li>{_esc(err)}</li>")
            heading = (
                "评测集回归校验拦截：修改影响了现有评测基线用例，未保存更改"
                if validation.regression_failures
                else ("过滤规则校验未通过，未保存更改" if attempted_save else "过滤规则校验未通过")
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{"".join(err_items_list)}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok and not regression_error:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验规则与 ReDoS</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            rule_id_val, safe_tab, "filters", id_field="rule_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    skip_reg_html = ""
    if has_regression_failures or regression_error:
        skip_label = (
            "我确认评测题库不可用，仍要跳过回归校验并强制保存"
            if regression_error
            else "我已核实上述评测集变化确属预期调整，忽略回归拦截并强制保存"
        )
        skip_reg_html = (
            '<label class="rag-regression-check">'
            '<input type="checkbox" name="skip_regression" value="1">'
            f"<span>{skip_label}</span></label>"
        )

    reset_block = (
        action_dialog(
            "rag-editor-filter-reset", "恢复默认规则",
            '<form method="post" action="/dashboard/admin/rag/filters/edit">'
            f'<input type="hidden" name="rule_id" value="{_esc(rule_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )
        if not is_create and not edit_conflict and is_seed_rule
        else ""
    )

    title = rule.title if rule is not None else rule_id_val
    heading = "新建消息过滤规则" if is_create else f"编辑过滤规则：{title}"
    draft_tester = _render_filter_tester_panel(
        title="使用当前编辑草稿实时试测（不保存、不写入数据库）",
        sample_text=test_sample,
        test_result=test_result,
        draft_source_id="rag-filter-md-editor",
        return_tab=safe_tab,
    )

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回消息过滤规则</a>'
        + (f'<code class="rag-file-code" title="{_esc(rule_id_val)}">{_esc(rule_id_val)}</code>' if rule_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">支持分类：<code>emergency</code> / <code>feedback</code> / <code>greeting</code> / <code>invalid</code> / <code>closing_ack</code> / <code>wechat_placeholder</code> / <code>same_case_fallback</code>。严格禁用未限定通配符（<code>.*</code> / <code>.+</code>）与嵌套量词以防 ReDoS；高风险规则保存前自动执行 <code>评测题库</code> 回归校验。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        f"{draft_tester}"
        '<form method="post" action="/dashboard/admin/rag/filters/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="rule_id" value="{_esc(rule_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-filter-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="过滤规则 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f"{skip_reg_html}"
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)


def _render_asset_validation_box(
    *,
    ok: bool,
    ok_title: str,
    meta_bits: Sequence[str],
    errors: Sequence[str],
    warnings: Sequence[str],
    fail_saved_title: str,
    fail_title: str,
    attempted_save: bool,
) -> str:
    warnings_html = ""
    if warnings:
        warn_items = "".join(f"<li>{_esc(w)}</li>" for w in warnings)
        warnings_html = (
            '<div class="rag-val-warn-block">'
            "<strong>提示（不阻塞保存）：</strong>"
            f'<ul class="rag-val-list">{warn_items}</ul>'
            "</div>"
        )
    if ok:
        return (
            '<div class="rag-val-box rag-val-box--ok" role="status">'
            f'<p class="rag-val-title">{_esc(ok_title)}</p>'
            f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
            f"{warnings_html}"
            "</div>"
        )
    err_items = "".join(f"<li>{_esc(err)}</li>" for err in errors)
    heading = fail_saved_title if attempted_save else fail_title
    return (
        '<div class="rag-val-box rag-val-box--error" role="alert">'
        f'<p class="rag-val-title">{_esc(heading)}</p>'
        f'<ul class="rag-val-list">{err_items}</ul>'
        f"{warnings_html}"
        "</div>"
    )


def render_prompt_markdown_editor_page(
    *,
    prompt: PromptDocument | None = None,
    markdown_content: str,
    return_tab: str = "prompts",
    validation: PromptMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
    base_error: str = "",
) -> str:
    """Render the admin editor for prompt Markdown or BASE.md."""
    is_create = create_mode or (prompt is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "prompts"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    prompt_id_val = "" if is_create else (prompt.prompt_id if prompt is not None else asset_id)
    is_system = not is_create and prompt is not None and not prompt.is_custom
    is_base = prompt_id_val == BASE_CONTEXT_FILENAME

    validation_html = render_notice_html(base_error, "error")
    if validation is not None:
        meta_bits = [
            f"ID：{validation.prompt_id}",
            f"标题：{validation.title}",
            f"槽位：{validation.slot}",
            f"正文：{validation.body_chars:,} 字",
        ]
        validation_html = _render_asset_validation_box(
            ok=validation.ok,
            ok_title="提示词校验通过，确认无误后可点击保存",
            meta_bits=meta_bits,
            errors=validation.errors,
            warnings=validation.warnings,
            fail_saved_title="提示词校验未通过，未保存更改",
            fail_title="提示词校验未通过",
            attempted_save=attempted_save,
        )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验提示词</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if is_base:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="save">保存并重新加载</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            prompt_id_val, safe_tab, "prompts", id_field="prompt_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and prompt is not None and prompt.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-prompt-reset", "恢复系统默认提示词",
            '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
            f'<input type="hidden" name="prompt_id" value="{_esc(prompt_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--prompt">系统必需提示词（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义 LLM 提示词（不参与模型调用）</span>'
    )
    title = prompt.title if prompt is not None else prompt_id_val
    heading = "新建自定义 LLM 提示词" if is_create else f"编辑 LLM 提示词：{title}"
    spec = SYSTEM_PROMPT_MAP.get(prompt_id_val)
    placeholder_hint = ""
    if spec is not None and spec.required_placeholders:
        ph = "、".join(f"<code>{{{_esc(p)}}}</code>" for p in spec.required_placeholders)
        placeholder_hint = f" 当前系统槽位必需保留占位符：{ph}。"

    field_label = "LLM 提示词 Markdown 内容"
    note = f'首行须为 YAML Frontmatter（含 <code>id</code>、<code>title</code>、<code>slot</code>、<code>enabled</code>）；正文非空（≤ {MAX_PROMPT_BODY_CHARS:,} 字）、禁止危险 HTML 标签；系统必需槽位会校验必需占位符与 <code>tier1_decision</code> 路由/工单键完整性。{placeholder_hint}'
    if is_base:
        heading = "编辑馆内常识：BASE.md"
        field_label = "馆内常识 Markdown 内容"
        role_badge = ""
        note = f"只写可公开的稳定事实，不写读者信息。内容用于理解读者表述，不作为答复的引用来源。使用 Markdown，无需 YAML，最多 {MAX_PROMPT_BODY_CHARS:,} 字。"

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回 LLM 提示词</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(prompt_id_val)}">{_esc(prompt_id_val)}</code>' if prompt_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">{note}</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/prompts/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="prompt_id" value="{_esc(prompt_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-prompt-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="{field_label}">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)


def render_policy_markdown_editor_page(
    *,
    policy: PolicyDocument | None = None,
    markdown_content: str,
    return_tab: str = "policies",
    validation: PolicyMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a system or custom policy rule (`policies/*.md`)."""
    is_create = create_mode or (policy is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "policies"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    policy_id_val = "" if is_create else (policy.policy_id if policy is not None else asset_id)
    is_system = not is_create and policy is not None and not policy.is_custom

    validation_html = ""
    if validation is not None:
        meta_bits = [
            f"ID：{validation.policy_id}",
            f"标题：{validation.title}",
            f"槽位：{validation.slot}",
            f"配置项：{len(validation.config)} 项",
        ]
        validation_html = _render_asset_validation_box(
            ok=validation.ok,
            ok_title="策略规则校验通过，确认无误后可点击保存",
            meta_bits=meta_bits,
            errors=validation.errors,
            warnings=validation.warnings,
            fail_saved_title="策略规则校验未通过，未保存更改",
            fail_title="策略规则校验未通过",
            attempted_save=attempted_save,
        )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验策略与安全</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            policy_id_val, safe_tab, "policies", id_field="policy_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and policy is not None and policy.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-policy-reset", "恢复系统默认策略",
            '<form method="post" action="/dashboard/admin/rag/policies/edit">'
            f'<input type="hidden" name="policy_id" value="{_esc(policy_id_val)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--policy">系统必需策略（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义策略规则（不会自动执行）</span>'
    )
    title = policy.title if policy is not None else policy_id_val
    heading = "新建自定义策略规则" if is_create else f"编辑策略规则：{title}"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回策略规则</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(policy_id_val)}">{_esc(policy_id_val)}</code>' if policy_id_val else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">首行须为 YAML Frontmatter（≤ {MAX_POLICY_FILE_BYTES // 1024} KiB）；系统策略自动校验数值边界、ReDoS 正则安全、合法邮箱/URL 及引用占位符（<code>{{source_url}}</code> / <code>{{section_title}}</code>）。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/policies/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="policy_id" value="{_esc(policy_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-policy-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="策略规则 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)
