"""UI HTML, XSS escaping, and Node.js JS runtime tests for Staff Feedback and Notifications."""

from __future__ import annotations

import base64
import hashlib
from html.parser import HTMLParser
import json
import shutil
import subprocess
import unittest

from support_backend.dashboard_staff_feedback import (
    STAFF_FEEDBACK_SCRIPT,
    STAFF_FEEDBACK_SCRIPT_SHA256,
    render_staff_feedback_page,
)
from support_backend.notifications import NOTIFICATION_SCRIPT


class _EventAttrCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.event_attrs: list[tuple[str, str]] = []
        self.script_tags: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.script_tags += 1
        for key, _ in attrs:
            if key.lower().startswith("on"):
                self.event_attrs.append((tag, key))


class StaffFeedbackUITests(unittest.TestCase):
    def test_script_sha256_and_xss_safe_rendering(self) -> None:
        expected_sha = base64.b64encode(
            hashlib.sha256(STAFF_FEEDBACK_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        self.assertEqual(STAFF_FEEDBACK_SCRIPT_SHA256, expected_sha)

        sample_items = [
            {
                "feedback_id": 7,
                "category": "bug",
                "title": '<script>alert("xss")</script>',
                "content": '正文 <img src=x onerror=alert(1)>',
                "page_context": '"><svg onload=alert(1)>',
                "status": "open",
                "submitter_username": "lib_a",
                "submitter_display_name": "<b>张馆员</b>",
                "created_at_utc8": "2026-12-09 09:30",
                "admin_reply": "<script>bad()</script>",
                "handled_by_display_name": "管理员",
                "handled_at_utc8": "2026-12-09 09:40",
                "attachments": [
                    {
                        "attachment_id": 12,
                        "kind": "image",
                        "original_filename": '"><img src=x>.png',
                        "mime_type": "image/png",
                        "byte_size": 2048,
                        "url": "/dashboard/staff-feedback/attachments/12",
                    },
                    {
                        "attachment_id": 13,
                        "kind": "video",
                        "original_filename": "bug-flow.webm",
                        "mime_type": "video/webm",
                        "byte_size": 40960,
                        "url": "/dashboard/staff-feedback/attachments/13",
                    },
                ],
            }
        ]
        lib_html = render_staff_feedback_page(
            sample_items,
            counts={"total": 1, "open": 1, "in_progress": 0, "resolved": 0, "closed": 0},
            is_admin=False,
            current_username="lib_a",
            unread_reply_ids=frozenset({7}),
        )
        adm_html = render_staff_feedback_page(
            sample_items,
            counts={"total": 1, "open": 1, "in_progress": 0, "resolved": 0, "closed": 0},
            is_admin=True,
            current_username="admin",
        )
        for out in (lib_html, adm_html):
            collector = _EventAttrCollector()
            collector.feed(out)
            self.assertEqual(collector.script_tags, 0)
            self.assertEqual(collector.event_attrs, [])
            self.assertNotIn("<script>", out)
            self.assertIn("&lt;script&gt;", out)
            self.assertIn("<video class=\"sfb-video-player\"", out)
            self.assertIn('data-full-src="/dashboard/staff-feedback/attachments/12"', out)

        for out in (lib_html, adm_html):
            head = out.split('id="staff-feedback-7"><summary>', 1)[1].split('</summary>', 1)[0]
            self.assertNotIn('正文', head)
            self.assertNotIn('<form', head)
        admin_summary = adm_html.split('<summary>', 1)[1].split('</summary>', 1)[0]
        self.assertIn('BUG 反馈', admin_summary)
        self.assertIn('&lt;b&gt;张馆员&lt;/b&gt;', admin_summary)
        self.assertIn('2026-12-09 09:30', admin_summary)
        self.assertNotIn('张馆员', lib_html)
        self.assertNotIn('action="/dashboard/staff-feedback/submit"', adm_html)
        self.assertIn('aria-controls="sfb-compose"', lib_html)
        self.assertIn('aria-controls="sfb-triage-7"', adm_html)
        self.assertIn('id="sfb-record-btn"', lib_html)
        self.assertIn("撤回反馈", lib_html)
        self.assertIn('action="/dashboard/admin/staff-feedback/7/update"', adm_html)

    def test_staff_feedback_js_screen_recording_files_xhr_and_lightbox(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for STAFF_FEEDBACK_SCRIPT VM tests")

        harness = r"""
const fs = require('fs');
const vm = require('vm');
const script = fs.readFileSync(0, 'utf8');

function makeNode(tag, id) {
  const attrs = {};
  const listeners = {};
  const children = [];
  const classSet = new Set();
  const node = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: id || '',
    type: '',
    name: '',
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    open: false,
    src: '',
    alt: '',
    title: '',
    controls: false,
    preload: '',
    playsInline: false,
    style: {},
    files: [],
    children,
    _text: '',
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); },
    get firstChild() { return children[0] || null; },
    classList: {
      add(c) { classSet.add(c); },
      remove(c) { classSet.delete(c); },
      contains(c) { return classSet.has(c); },
    },
    setAttribute(k, v) {
      attrs[k] = String(v);
      if (k === 'id') node.id = String(v);
      if (k === 'open') node.open = true;
    },
    getAttribute(k) {
      if (k === 'open') return node.open ? '' : null;
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    removeAttribute(k) {
      delete attrs[k];
      if (k === 'open') node.open = false;
    },
    appendChild(ch) { children.push(ch); ch.parentNode = node; return ch; },
    removeChild(ch) {
      const idx = children.indexOf(ch);
      if (idx >= 0) children.splice(idx, 1);
      return ch;
    },
    addEventListener(type, fn) {
      listeners[type] = listeners[type] || [];
      listeners[type].push(fn);
    },
    dispatchEvent(ev) {
      (listeners[ev.type] || []).slice().forEach(fn => fn(ev));
    },
    querySelector(sel) {
      if (sel === 'input[name="page_context"]') return ctxInput;
      if (sel === 'input[name="title"]') return titleInput;
      if (sel === 'input[name="category"]:checked') return permRadio.checked ? permRadio : bugRadio;
      if (sel === '.media-lightbox-img' || sel === 'img') return children.find(c => c.tagName === 'IMG') || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[name="category"]') return [bugRadio, permRadio];
      return [];
    },
    closest(sel) {
      if (sel === '.sfb-img-thumb[data-full-src]' && classSet.has('sfb-img-thumb') && attrs['data-full-src']) return node;
      if (sel === '.sfb-preview-remove' && classSet.has('sfb-preview-remove')) return node;
      return null;
    },
    showModal() { node.open = true; },
    close() { node.open = false; node.dispatchEvent({ type: 'close' }); },
    focus() {},
  };
  return node;
}

const form = makeNode('FORM', 'sfb-submit-form');
form.setAttribute('action', '/dashboard/staff-feedback/submit');
const bugRadio = makeNode('INPUT'); bugRadio.checked = true; bugRadio.value = 'bug';
bugRadio.setAttribute('data-placeholder', 'bug placeholder');
const permRadio = makeNode('INPUT'); permRadio.checked = false; permRadio.value = 'permission';
permRadio.setAttribute('data-placeholder', 'perm placeholder');
const titleInput = makeNode('INPUT'); titleInput.value = '测试反馈';
const ctxInput = makeNode('INPUT'); ctxInput.value = '';
const ta = makeNode('TEXTAREA', 'sfb-content-textarea'); ta.value = '复现过程如下';
const fileInp = makeNode('INPUT', 'sfb-file-input');
const dropzone = makeNode('DIV', 'sfb-dropzone');
const recBtn = makeNode('BUTTON', 'sfb-record-btn');
const recAudioChk = makeNode('INPUT', 'sfb-record-audio');
const recAudioOpt = makeNode('LABEL', 'sfb-audio-opt');
const recBar = makeNode('DIV', 'sfb-rec-bar'); recBar.hidden = true;
const recTimer = makeNode('SPAN', 'sfb-rec-timer');
const recSize = makeNode('SPAN', 'sfb-rec-size');
const recStop = makeNode('BUTTON', 'sfb-rec-stop');
const recCancel = makeNode('BUTTON', 'sfb-rec-cancel');
const prevWrap = makeNode('DIV', 'sfb-preview-wrap'); prevWrap.hidden = true;
const prevSummary = makeNode('SPAN', 'sfb-preview-summary');
const prevList = makeNode('DIV', 'sfb-preview-list');
const clearBtn = makeNode('BUTTON', 'sfb-clear-files');
const progWrap = makeNode('DIV', 'sfb-upload-progress'); progWrap.hidden = true;
const progBar = makeNode('DIV', 'sfb-upload-bar');
const progLbl = makeNode('SPAN', 'sfb-upload-label');
const errEl = makeNode('SPAN', 'sfb-form-error');
const submitBtn = makeNode('BUTTON', 'sfb-submit-btn');

const byId = {
  'sfb-submit-form': form,
  'sfb-content-textarea': ta,
  'sfb-file-input': fileInp,
  'sfb-dropzone': dropzone,
  'sfb-record-btn': recBtn,
  'sfb-record-audio': recAudioChk,
  'sfb-audio-opt': recAudioOpt,
  'sfb-rec-bar': recBar,
  'sfb-rec-timer': recTimer,
  'sfb-rec-size': recSize,
  'sfb-rec-stop': recStop,
  'sfb-rec-cancel': recCancel,
  'sfb-preview-wrap': prevWrap,
  'sfb-preview-summary': prevSummary,
  'sfb-preview-list': prevList,
  'sfb-clear-files': clearBtn,
  'sfb-upload-progress': progWrap,
  'sfb-upload-bar': progBar,
  'sfb-upload-label': progLbl,
  'sfb-form-error': errEl,
  'sfb-submit-btn': submitBtn,
};

const bodyNode = makeNode('BODY');
const docListeners = {};
const winListeners = {};
let trackStopped = 0;
let revokedUrls = [];
let createdObjUrls = 0;
let xhrSent = null;
let redirectedTo = '';
const feedbackCalls = [];

class FakeFile {
  constructor(parts, name, opts) {
    this.parts = parts;
    this.name = name;
    this.type = (opts && opts.type) || '';
    this.size = parts.reduce((a, p) => a + (p.size || p.length || 0), 0);
  }
}
class FakeBlob {
  constructor(parts, opts) {
    this.parts = parts;
    this.type = (opts && opts.type) || '';
    this.size = parts.reduce((a, p) => a + (p.size || p.length || 0), 0);
  }
}
class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v, name) { this.entries.push([k, v, name || '']); }
}
class FakeMediaRecorder {
  static isTypeSupported(m) { return m === 'video/webm;codecs=vp8' || m === 'video/webm'; }
  constructor(stream, opts) {
    this.stream = stream;
    this.mimeType = (opts && opts.mimeType) || 'video/webm';
    this.state = 'inactive';
  }
  start() {
    this.state = 'recording';
    this.ondataavailable({ data: { size: 4096 } });
  }
  stop() {
    this.state = 'inactive';
    if (this.onstop) this.onstop();
  }
}
class FakeXHR {
  constructor() {
    this.headers = {};
    this.upload = {};
    this.status = 200;
    this.responseText = JSON.stringify({ ok: true, feedback_id: 9, redirect_url: '/dashboard/staff-feedback?result=created#staff-feedback-9' });
  }
  open(m, url) { this.method = m; this.url = url; }
  setRequestHeader(k, v) { this.headers[k] = v; }
  send(fd) {
    xhrSent = { method: this.method, url: this.url, headers: this.headers, entries: fd.entries };
    if (this.upload.onprogress) this.upload.onprogress({ lengthComputable: true, loaded: 50, total: 100 });
    this.onload();
  }
}

  const sandbox = {
    location: { href: 'https://dashboard.example/dashboard/staff-feedback', origin: 'https://dashboard.example', pathname: '/dashboard/staff-feedback', assign(u) { redirectedTo = u; } },
    URL: Object.assign(function(u, b) { return new globalThis.URL(u, b); }, {
      createObjectURL() { createdObjUrls += 1; return 'blob:https://dashboard.example/' + createdObjUrls; },
      revokeObjectURL(u) { revokedUrls.push(u); },
    }),
    Blob: FakeBlob,
    File: FakeFile,
    FormData: FakeFormData,
    MediaRecorder: FakeMediaRecorder,
    XMLHttpRequest: FakeXHR,
    setInterval,
    clearInterval,
    Date,
    Math,
    navigator: {
      mediaDevices: {
        getDisplayMedia() {
          const track = { stop() { trackStopped += 1; }, addEventListener() {} };
          return Promise.resolve({ getTracks: () => [track], getVideoTracks: () => [track] });
        },
      },
    },
    document: {
      body: bodyNode,
      referrer: 'https://dashboard.example/dashboard/librarian',
      getElementById(id) { return byId[id] || null; },
      createElement(tag) { return makeNode(tag); },
      addEventListener(t, fn) { docListeners[t] = docListeners[t] || []; docListeners[t].push(fn); },
    },
    window: null,
  };
  sandbox.window = {
    MediaRecorder: FakeMediaRecorder,
    XMLHttpRequest: FakeXHR,
    FormData: FakeFormData,
    Blob: FakeBlob,
    File: FakeFile,
    URL: sandbox.URL,
    isSecureContext: true,
    location: sandbox.location,
    __dashboardFeedback: {
      showLoading(t, m) { feedbackCalls.push(['loading', t, m]); },
      showError(t, m) { feedbackCalls.push(['error', t, m]); },
    },
    addEventListener(t, fn) { winListeners[t] = winListeners[t] || []; winListeners[t].push(fn); },
  };

vm.runInNewContext(script, sandbox);

(async () => {
  // 1. Referrer pre-filled page_context
  if (ctxInput.value !== '馆员工作台') throw new Error('expected referrer prefill, got ' + ctxInput.value);

  // 2. Category switch updates placeholder
  permRadio.checked = true; bugRadio.checked = false;
  permRadio.dispatchEvent({ type: 'change', target: permRadio });
  if (ta.getAttribute('placeholder') !== 'perm placeholder') throw new Error('placeholder did not update');

  // 3. Start & stop screen recording attaches WebM video and stops tracks
  recBtn.dispatchEvent({ type: 'click' });
  await new Promise(r => setTimeout(r, 15));
  if (recBar.hidden !== false) throw new Error('recording bar should be visible');
  recStop.dispatchEvent({ type: 'click' });
  if (trackStopped < 1) throw new Error('stream tracks were not stopped');
  if (prevWrap.hidden !== false || prevList.children.length !== 1) throw new Error('recorded video preview missing');

  // 4. Paste an image screenshot
  ta.dispatchEvent({
    type: 'paste',
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => new FakeFile([new Uint8Array(64)], 'clip.png', { type: 'image/png' }) }] },
  });
  if (prevList.children.length !== 2) throw new Error('pasted image preview missing');

  // 5. Lightbox opens for valid attachment URL and ignores invalid
  const thumb = makeNode('BUTTON');
  thumb.classList.add('sfb-img-thumb');
  thumb.setAttribute('data-full-src', '/dashboard/staff-feedback/attachments/5');
  docListeners.click.forEach(fn => fn({ target: thumb, preventDefault() {} }));
  const dlg = byId['sfb-lightbox-dialog'] || bodyNode.children.find(c => c.id === 'sfb-lightbox-dialog');
  if (!dlg || !dlg.open) throw new Error('lightbox should open');
  dlg.close();

  // 6. Submit XHR sends FormData with 2 attachments and redirects
  form.dispatchEvent({ type: 'submit', preventDefault() {} });
  if (!xhrSent) throw new Error('XHR not sent');
  const attEntries = xhrSent.entries.filter(e => e[0] === 'attachments');
  if (attEntries.length !== 2) throw new Error('expected 2 attachments, got ' + attEntries.length);
  if (redirectedTo !== '/dashboard/staff-feedback?result=created#staff-feedback-9') throw new Error('unexpected redirect ' + redirectedTo);
  if (revokedUrls.length < 2) throw new Error('expected ObjectURL revocation');
  console.log('SFB_VM_OK');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        script_json = json.dumps(STAFF_FEEDBACK_SCRIPT)
        proc = subprocess.run(
            [node_bin, "-e", harness.replace("fs.readFileSync(0, 'utf8')", script_json)],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("SFB_VM_OK", proc.stdout)

    def test_notification_script_staff_feedback_polling_and_backward_compat(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for NOTIFICATION_SCRIPT VM tests")

        harness = r"""
const vm = require('vm');
const script = __SCRIPT__;

function runScenario(mode) {
  const store = {};
  const fetches = [];
  const toasts = [];
  const nativeCalls = [];
  const staffBadge = { hidden: true, textContent: '' };
  const openBadge = { hidden: true, textContent: '', classList: { toggle() {}, remove() {} } };
  const filtered = mode === 'filtered';
  const pageUrl = 'https://dashboard.example/dashboard/staff-feedback?status=resolved&page=2';
  let refreshedUnread = '0';
  const refreshedPanel = { getAttribute: key => key === 'data-unread-reply-count' ? refreshedUnread : null };
  let refreshed = false;
  let onPageSwap;
  const panel = {
    isConnected: true,
    querySelectorAll() { return []; },
    replaceWith(next) { refreshed = next === refreshedPanel; },
  };
  const tabs = { replaceWith() {} };
  const bar = {
    attrs: {
      'data-poll-url': '/dashboard/notifications/poll',
      'data-icon-url': '/icon.png',
      'data-initial-open': '0',
      'data-initial-emergency': '0',
      'data-level': '2',
    },
    getAttribute(k) { return this.attrs[k] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
  };
  const toastBox = {
    children: [],
    appendChild(n) { this.children.push(n); toasts.push(n); },
    removeChild(n) { const i = this.children.indexOf(n); if (i >= 0) this.children.splice(i, 1); },
    get firstChild() { return this.children[0] || null; },
  };

  let pollIdx = 0;
  function makeElem(tag) {
    return {
      tagName: tag.toUpperCase(),
      children: [],
      textContent: '',
      className: '',
      href: '',
      setAttribute() {},
      addEventListener() {},
      appendChild(c) { this.children.push(c); },
    };
  }
  const responses = mode === 'legacy'
    ? [{ open_count: 0, emergency_count: 0, latest_id: 10, items: [] }, { open_count: 0, emergency_count: 0, latest_id: 10, items: [] }]
    : mode === 'admin'
      ? [
          { open_count: 0, emergency_count: 0, latest_id: 1, items: [], staff_feedback_latest_id: 5, staff_feedback_open_count: 1, staff_feedback_has_more: false, staff_feedback_items: [] },
          { open_count: 0, emergency_count: 0, latest_id: 1, items: [], staff_feedback_latest_id: 6, staff_feedback_open_count: 2, staff_feedback_has_more: false, staff_feedback_items: [{ feedback_id: 6, category: 'bug', title: '录制测试', content_preview: '无法发送', submitter_name: '陈馆员', created_hm: '10:05', target_url: '/dashboard/staff-feedback#staff-feedback-6' }] },
        ]
      : [
          { open_count: 0, emergency_count: 0, latest_id: 1, items: [], staff_feedback_unread_reply_count: 3, ...(filtered ? { staff_feedback_revision: 1 } : {}) },
        ];

  let nextTimerFn = null;
  function FakeNotif(title, opts) { nativeCalls.push({ title, opts }); }
  FakeNotif.permission = 'granted';

  const sandbox = {
    setTimeout(fn) { nextTimerFn = fn; return 1; },
    clearTimeout() {},
    Date,
    Math,
    fetch(url, options) {
      fetches.push(url);
      if (filtered && url === pageUrl) {
        refreshedUnread = options?.headers?.['X-Requested-With'] === 'staff-feedback-refresh' ? '2' : '0';
        return Promise.resolve({ ok: true, text: () => Promise.resolve('refreshed feedback') });
      }
      const body = responses[Math.min(pollIdx++, responses.length - 1)];
      return Promise.resolve({ status: 200, ok: true, json: () => Promise.resolve(body) });
    },
    DOMParser: class {
      parseFromString(text) {
        if (text !== 'refreshed feedback') throw new Error('wrong page response');
        return { querySelector(sel) { return sel === '.sfb-list-panel' ? refreshedPanel : {}; } };
      }
    },
    document: {
      title: '测试页',
      hidden: false,
      getElementById(id) {
        if (id === 'dashboard-notif-bar') return bar;
        if (id === 'dashboard-notif-toasts') return toastBox;
        return null;
      },
      querySelector(sel) {
        if (sel === '[data-notif-open-badge]') return openBadge;
        if (sel === '[data-notif-staff-feedback-badge]') return staffBadge;
        if (filtered && sel === '.sfb-list-panel') return panel;
        if (filtered && sel === 'nav[aria-label="反馈状态筛选"]') return tabs;
        if (filtered && sel === '.sfb-list-panel[data-unread-reply-count]') {
          return { getAttribute: key => key === 'data-unread-reply-count' ? '1' : null };
        }
        return null;
      },
      createElement: makeElem,
      addEventListener() {},
    },
    window: {
      Notification: FakeNotif,
      isSecureContext: true,
      location: { href: filtered ? pageUrl : 'https://dashboard.example/dashboard/admin', hash: '' },
      localStorage: {
        getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
        setItem(k, v) { store[k] = String(v); },
        removeItem(k) { delete store[k]; },
      },
      addEventListener(event, handler) {
        if (event === 'dashboard:content-swapped') onPageSwap = handler;
      },
      dispatchEvent() {},
    },
  };
  sandbox.Notification = FakeNotif;
  sandbox.location = sandbox.window.location;

  vm.runInNewContext(script, sandbox);
  return new Promise(resolve => {
    setTimeout(() => {
      if (nextTimerFn && mode !== 'librarian' && !filtered) {
        nextTimerFn();
        setTimeout(() => resolve({ fetches, staffBadge, nativeCalls, toasts }), 20);
      } else {
        resolve({ fetches, staffBadge, nativeCalls, toasts, refreshed, swapPage: () => onPageSwap?.() });
      }
    }, 20);
  });
}

(async () => {
  const leg = await runScenario('legacy');
  if (leg.fetches[1] !== '/dashboard/notifications/poll?after_id=10') {
    throw new Error('legacy URL drifted: ' + leg.fetches[1]);
  }
  const adm = await runScenario('admin');
  if (!adm.fetches[1].includes('after_staff_feedback_id=5')) {
    throw new Error('missing staff feedback cursor on second poll: ' + adm.fetches[1]);
  }
  if (adm.staffBadge.textContent !== '2' || adm.staffBadge.hidden !== false) {
    throw new Error('admin badge not updated');
  }
  if (adm.nativeCalls.length !== 1 || !adm.nativeCalls[0].title.includes('BUG 反馈')) {
    throw new Error('admin notification not fired');
  }
  const lib = await runScenario('librarian');
  if (lib.staffBadge.textContent !== '3' || lib.staffBadge.hidden !== false) {
    throw new Error('librarian unread reply badge not updated');
  }
  const filtered = await runScenario('filtered');
  if (!filtered.refreshed) throw new Error('filtered feedback page was not refreshed');
  if (filtered.staffBadge.textContent !== '2' || filtered.staffBadge.hidden !== false) {
    throw new Error('refresh lost unread replies outside the current page');
  }
  filtered.swapPage();
  if (filtered.staffBadge.textContent !== '1' || filtered.staffBadge.hidden !== false) {
    throw new Error('page navigation did not apply the remaining unread count');
  }
  console.log('NOTIF_SFB_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            [node_bin, "-e", harness.replace("__SCRIPT__", json.dumps(NOTIFICATION_SCRIPT))],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("NOTIF_SFB_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
