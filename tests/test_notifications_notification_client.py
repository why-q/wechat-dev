from __future__ import annotations

import json
import unittest
from support_backend.notifications import (
    NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT,
)

if __package__:
    from tests._notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )
else:
    from _notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )

class NotificationRouteAndCSPTestsNotificationClient(_NotificationRouteAndCSPTestsSupport):
    def test_notification_client_js_burst_pagination_and_db_reset_cursor(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT cursor test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(initialCursor, responses, { storage = {}, scope = null } = {}) {
  if (initialCursor !== null) {
    storage['library_dashboard_notif_cursor_v1'] = String(initialCursor);
  }
  const fetchedUrls = [];
  const fetchedScopes = [];
  const nativeCalls = [];
  let respIdx = 0;
  let scheduledCallback = null;

  function makeEl(attrs) {
    const el = {
      attributes: Object.assign({}, attrs || {}),
      children: [],
      get firstChild() { return this.children[0] || null; },
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      className: '',
      href: '',
      classList: { toggle() {}, add() {}, remove() {} },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener() {},
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
    };
    return el;
  }

  const bar = makeEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
    'data-notification-scope': scope,
  });
  const elements = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': makeEl(),
    'dashboard-notif-label': makeEl(),
    'dashboard-notif-test': makeEl(),
    'dashboard-notif-toasts': makeEl(),
  };

  function FakeNotification(title, opts) {
    nativeCalls.push({ title, body: opts && opts.body, tag: opts && opts.tag });
  }
  FakeNotification.permission = 'granted';
  FakeNotification.requestPermission = () => Promise.resolve('granted');

  global.window = {
    Notification: FakeNotification,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
    addEventListener() {},
    focus() {},
  };
  global.document = {
    title: 'Dashboard',
    hidden: false,
    getElementById(id) { return elements[id] || null; },
    querySelector() { return makeEl(); },
    createElement() { return makeEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => {
    if (ms === 5000 || ms >= 10000) scheduledCallback = fn;
    return 1;
  };
  global.clearTimeout = () => {};
  global.fetch = (url, options) => {
    fetchedUrls.push(url);
    fetchedScopes.push(options.headers['X-Dashboard-Notification-Scope']);
    const payload = responses[respIdx++];
    if (payload === null) return Promise.resolve({ ok: false, status: 403 });
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(payload),
    });
  };

  eval(scriptSrc);

  return (async () => {
    // Wait microtasks for initial pollOnce()
    for (let i = 0; i < 10; i++) await Promise.resolve();
    while (respIdx < responses.length && scheduledCallback) {
      const fn = scheduledCallback;
      scheduledCallback = null;
      fn();
      for (let i = 0; i < 10; i++) await Promise.resolve();
    }
    return {
      fetchedUrls,
      fetchedScopes,
      nativeCalls,
      toastBodies: elements['dashboard-notif-toasts'].children.flatMap((card) =>
        card.children.filter((el) => el.className === 'notif-toast-body').map((el) => el.textContent)),
      finalCursor: storage['library_dashboard_notif_cursor_v1'],
    };
  })();
}

(async () => {
  // Scenario 1: >20 burst (25 items: first page 101..120 with latest_id=125, second page 121..125)
  const page1 = [];
  for (let i = 101; i <= 120; i++) {
    page1.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const page2 = [];
  for (let i = 121; i <= 125; i++) {
    page2.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const burst = await runScenario(100, [
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page1 },
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page2 },
  ]);

  // Scenario 2: has_more=true with smaller page size
  const hasMore = await runScenario(10, [
    { latest_id: 30, has_more: true, open_count: 2, emergency_count: 0, items: [
      { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'a' },
      { notification_id: 12, case_id: 12, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'b' },
    ]},
    { latest_id: 30, has_more: false, open_count: 2, emergency_count: 0, items: [
      { notification_id: 30, case_id: 30, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'c' },
    ]},
  ]);

  // Scenario 3: DB reset (client cursor=500, server latest_id=3 -> resets to 3, then receives item 4)
  const dbReset = await runScenario(500, [
    { latest_id: 3, open_count: 0, emergency_count: 0, items: [] },
    { latest_id: 4, open_count: 1, emergency_count: 0, items: [
      { notification_id: 4, case_id: 4, reason_code: 'emergency', reason_label: '紧急事项', message_preview: 'after reset' },
    ]},
  ]);

  // Scenario 4: Multi-tab race where another tab advances localStorage cursor to 100 while this tab
  // receives a truncated (has_more=true) older page with latest_id=25 < 100 -> MUST NOT rewind cursor!
  const multiTabNoRewind = await (async () => {
    const store = {
      library_dashboard_notif_enabled_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
    };
    const fetchedUrls = [];
    const nativeCalls = [];
    function mkEl(attrs) {
      return {
        attributes: Object.assign({}, attrs || {}),
        textContent: '',
        hidden: false,
        disabled: false,
        title: '',
        className: '',
        classList: { toggle() {}, add() {}, remove() {} },
        getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        addEventListener() {},
        appendChild(c) { c.parentNode = this; return c; },
        removeChild() {},
        querySelector() { return null; },
      };
    }
    const bar = mkEl({
      'data-poll-url': '/dashboard/notifications/poll',
      'data-icon-url': '/icon.png',
      'data-initial-open': '0',
      'data-initial-emergency': '0',
    });
    const elems = {
      'dashboard-notif-bar': bar,
      'dashboard-notif-toggle': mkEl(),
      'dashboard-notif-label': mkEl(),
      'dashboard-notif-test': mkEl(),
      'dashboard-notif-toasts': mkEl(),
    };
    function FakeNotif(title, opts) { nativeCalls.push({ title, opts }); }
    FakeNotif.permission = 'granted';
    global.window = {
      Notification: FakeNotif,
      isSecureContext: true,
      localStorage: {
        getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
        setItem(k, v) { store[k] = String(v); },
      },
      location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
      addEventListener() {},
      focus() {},
    };
    global.document = {
      title: 'Test',
      hidden: false,
      getElementById(id) { return elems[id] || null; },
      querySelector() { return mkEl(); },
      createElement() { return mkEl(); },
      addEventListener() {},
    };
    global.setTimeout = () => 1;
    global.clearTimeout = () => {};
    global.fetch = (url) => {
      fetchedUrls.push(url);
      // Simulate another tab advancing localStorage cursor to 100 while fetch is in flight
      store.library_dashboard_notif_cursor_v1 = '100';
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          latest_id: 25,
          has_more: true,
          open_count: 5,
          emergency_count: 0,
          items: [
            { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'old' },
          ],
        }),
      });
    };
    eval(scriptSrc);
    for (let j = 0; j < 10; j++) await Promise.resolve();
    return { fetchedUrls, nativeCalls, finalCursor: store.library_dashboard_notif_cursor_v1 };
  })();

  // Old shared storage and another account's later polls must not skip this department's event.
  const storage = { library_dashboard_notif_cursor_v1: '999', library_dashboard_notif_level_v1: '1' };
  const staff = { storage, scope: 'staff-circulation' };
  const other = { storage, scope: 'admin-all' };
  const newDepartment = { storage, scope: 'staff-subject' };
  const bootstrap = {
    latest_id: 10, inbound_latest_id: 11, monitor_latest_id: 12,
    announcement_latest_seq: 13, staff_feedback_latest_id: 14,
  };
  const delta = {
    latest_id: 100, inbound_latest_id: 101, monitor_latest_id: 102,
    announcement_latest_seq: 103, staff_feedback_latest_id: 104,
    items: [{ notification_id: 15, case_id: 7, reason_code: 'staff_todo', message_preview: '合成部门待办' }],
  };
  const staffFirst = await runScenario(null, [bootstrap], staff);
  const otherAccount = await runScenario(null, [bootstrap, delta], other);
  const staffReturn = await runScenario(null, [delta], staff);
  const sameScopeTab = await runScenario(null, [delta], staff);
  const moved = await runScenario(null, [delta], newDepartment);
  const staleTab = await runScenario(null, [null, delta], staff);
  console.log(JSON.stringify({ burst, hasMore, dbReset, multiTabNoRewind,
    staffFirst, otherAccount, staffReturn, sameScopeTab, moved, staleTab }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # Burst: first poll advances to 120 (not 125!), second poll requests after_id=120 and catches 121..125
        self.assertEqual(
            out["burst"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=100",
                "/dashboard/notifications/poll?after_id=120",
            ],
        )
        self.assertEqual(out["burst"]["finalCursor"], "125")
        self.assertEqual(len(out["burst"]["nativeCalls"]), 2)
        self.assertIn("20 条", out["burst"]["nativeCalls"][0]["title"])
        self.assertIn("5 条", out["burst"]["nativeCalls"][1]["title"])

        # Explicit has_more=true: advances only to max item ID (12), then polls after_id=12
        self.assertEqual(
            out["hasMore"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10",
                "/dashboard/notifications/poll?after_id=12",
            ],
        )
        self.assertEqual(out["hasMore"]["finalCursor"], "30")
        self.assertEqual(len(out["hasMore"]["nativeCalls"]), 2)

        # DB reset: cursor=500 with latest_id=3 resets to 3, next poll requests after_id=3 and notifies item 4
        self.assertEqual(
            out["dbReset"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=500",
                "/dashboard/notifications/poll?after_id=3",
            ],
        )
        self.assertEqual(out["dbReset"]["finalCursor"], "4")
        self.assertEqual(len(out["dbReset"]["nativeCalls"]), 1)
        self.assertIn("紧急事项", out["dbReset"]["nativeCalls"][0]["title"])

        # Multi-tab truncated page: cursor stays at 100 (NOT rewound to 25) and no duplicate alerts fire
        self.assertEqual(out["multiTabNoRewind"]["finalCursor"], "100")
        self.assertEqual(out["multiTabNoRewind"]["nativeCalls"], [])

        poll_path = "/dashboard/notifications/poll"
        baseline_poll = f"{poll_path}?after_id=10&after_monitor_id=12&after_inbound_id=11&after_announcement_seq=13&after_staff_feedback_id=14"
        self.assertEqual(out["staffFirst"]["fetchedUrls"], [poll_path])
        self.assertEqual(out["otherAccount"]["fetchedUrls"], [poll_path, baseline_poll])
        self.assertEqual(out["staffReturn"]["fetchedUrls"], [baseline_poll])
        self.assertEqual(out["staffReturn"]["fetchedScopes"], ["staff-circulation"])
        staff_call, = out["staffReturn"]["nativeCalls"]
        other_call, = out["otherAccount"]["nativeCalls"]
        self.assertNotIn("合成部门待办", staff_call["body"])
        self.assertEqual(out["staffReturn"]["toastBodies"], ["合成部门待办"])
        self.assertNotEqual(staff_call["tag"], other_call["tag"])
        self.assertEqual(out["sameScopeTab"]["fetchedUrls"], [
            f"{poll_path}?after_id=100&after_monitor_id=102&after_inbound_id=101&after_announcement_seq=103&after_staff_feedback_id=104",
        ])
        self.assertEqual(out["sameScopeTab"]["nativeCalls"], [])
        self.assertEqual(out["moved"]["fetchedUrls"], [poll_path])
        self.assertEqual(out["staleTab"]["fetchedScopes"], ["staff-circulation"])
        self.assertEqual(out["staleTab"]["nativeCalls"], [])

    def test_notification_url_helper_and_client_js_focus_case_normalization(self):
        import shutil
        import subprocess
        from support_backend.notifications import build_case_target_url

        self.assertEqual(
            build_case_target_url(42),
            "/dashboard/librarian?view=cases&focus_case=42#case-42",
        )
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin)
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');
const toastHrefs = [];
const clickNavUrls = [];
function makeEl(attrs) {
  const listeners = {};
  return {
    attributes: Object.assign({}, attrs || {}),
    children: [],
    textContent: '',
    hidden: false,
    disabled: false,
    title: '',
    className: '',
    href: '',
    classList: { toggle() {}, add() {}, remove() {} },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener(ev, fn) { listeners[ev] = fn; },
    trigger(ev, e) { if (listeners[ev]) listeners[ev](e); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
    querySelector() { return null; },
  };
}
const toasts = makeEl();
const bar = makeEl({
  'data-poll-url': '/dashboard/notifications/poll',
  'data-icon-url': '/icon.png',
  'data-initial-open': '0',
  'data-initial-emergency': '0',
});
const elements = {
  'dashboard-notif-bar': bar,
  'dashboard-notif-toggle': makeEl(),
  'dashboard-notif-label': makeEl(),
  'dashboard-notif-test': makeEl(),
  'dashboard-notif-toasts': toasts,
};
const createdLinks = [];
function FakeNotification(title, opts) {}
FakeNotification.permission = 'granted';
const loc = {
  _href: 'https://dashboard.example/dashboard/admin',
  get href() { return this._href; },
  set href(v) { this._href = v; clickNavUrls.push(v); },
  pathname: '/dashboard/admin',
  hash: '',
};
global.window = {
  Notification: FakeNotification,
  isSecureContext: true,
  localStorage: {
    _s: { library_dashboard_notif_cursor_v1: '10' },
    getItem(k) { return Object.prototype.hasOwnProperty.call(this._s, k) ? this._s[k] : null; },
    setItem(k, v) { this._s[k] = String(v); },
  },
  location: loc,
  addEventListener() {},
  focus() {},
};
global.document = {
  title: 'Admin',
  hidden: false,
  getElementById(id) { return elements[id] || null; },
  querySelector() { return makeEl(); },
  createElement(tag) {
    const el = makeEl();
    if (tag === 'a') createdLinks.push(el);
    return el;
  },
  addEventListener() {},
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
global.fetch = () => Promise.resolve({
  ok: true,
  status: 200,
  json: () => Promise.resolve({
    latest_id: 11,
    open_count: 1,
    emergency_count: 0,
    items: [{
      notification_id: 11,
      case_id: 77,
      reason_code: 'fallback',
      reason_label: '智能客服兜底',
      message_preview: '测试翻页定位',
      target_url: '/dashboard/librarian?view=cases#case-77',
    }],
  }),
});
eval(scriptSrc);
(async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
  createdLinks.forEach((a) => {
    toastHrefs.push(a.href);
    a.trigger('click', { preventDefault() {} });
  });
  console.log(JSON.stringify({ toastHrefs, clickNavUrls }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTIFICATION_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["toastHrefs"], ["/dashboard/librarian?view=cases&focus_case=77#case-77"])
        self.assertEqual(
            out["clickNavUrls"],
            ["https://dashboard.example/dashboard/librarian?view=cases&focus_case=77#case-77"],
        )

    def test_notice_toast_script_injected_and_csp_hashed_for_all_authenticated_pages(self):
        notice_hash = f"'sha256-{NOTICE_TOAST_SCRIPT_SHA256}'"
        for path in ("/dashboard/admin", "/dashboard/librarian", "/dashboard/presets", "/dashboard/admin/models"):
            resp = self.client.request(
                "GET",
                path,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn(NOTICE_TOAST_SCRIPT, resp.text, msg=path)
            self.assertIn(notice_hash, resp.headers["content-security-policy"], msg=path)

        # Reviewer-only user also receives the in-page notice toast region & script (without polling script)
        presets_page = self.client.request(
            "GET",
            "/dashboard/presets",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(presets_page.status_code, 200)
        self.assertIn('id="dashboard-notif-toasts"', presets_page.text)
        self.assertIn(NOTICE_TOAST_SCRIPT, presets_page.text)
        self.assertIn(notice_hash, presets_page.headers["content-security-policy"])
        self.assertNotIn(NOTIFICATION_SCRIPT, presets_page.text)

        # Login page keeps inline form error without notice toast script
        login_page = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn(NOTICE_TOAST_SCRIPT, login_page.text)

    def test_notice_toast_client_js_promotes_page_notices_without_browser_notification(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTICE_TOAST_SCRIPT test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    href: '',
    style: {},
    hidden: false,
    open: false,
    focused: false,
    children: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    hasAttribute(k) { return k in attrs; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, payload) {
      const evt = Object.assign({ target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
      (listeners[ev] || []).forEach((fn) => fn(evt));
      return evt;
    },
    showModal() { this.open = true; this.setAttribute('open', ''); },
    close() { this.open = false; this.removeAttribute('open'); },
    focus() { this.focused = true; },
    classList: {
      contains(cls) { return el.className.split(/\s+/).includes(cls); },
    },
  };
  return el;
}

function mkNotice(classes, role, text, insideCard, extraAttrs) {
  const el = mkEl('p');
  el.className = classes.join(' ');
  el.textContent = text;
  if (role) el.setAttribute('role', role);
  if (extraAttrs) {
    Object.keys(extraAttrs).forEach((k) => el.setAttribute(k, extraAttrs[k]));
  }
  el.closest = (sel) => (insideCard ? { tagName: 'SECTION' } : null);
  return el;
}

const okNotice = mkNotice(['form-notice'], 'status', '模型配置已保存并立即热生效。', false);
const warnNotice = mkNotice(['form-notice', 'form-notice--warn'], 'status', '部分字段已使用默认值。', false);
const errNotice = mkNotice(
  ['form-notice', 'form-notice--error'],
  'alert',
  '发布被驳回：未通过 AI 双审校验。',
  false,
  {
    'data-feedback-title': 'AI 终审未通过',
    'data-feedback-details': JSON.stringify(['包含隐私字段', '修改建议：删除学号后重试']),
  }
);
const inlineCardNotice = mkNotice(['form-notice', 'form-notice--error'], 'alert', '语料缺口提示', true);
const keepModalCard = mkNotice(
  ['models-probe-card', 'models-probe-card--ok'],
  'status',
  '卡片原文',
  true,
  {
    'data-feedback-modal': '1',
    'data-feedback-keep': '1',
    'data-feedback-kind': 'success',
    'data-feedback-title': '模型连通测试成功',
    'data-feedback-message': '目标模型连通正常',
    'data-feedback-details': JSON.stringify(['deepseek-chat · 耗时 412 ms']),
  }
);

const body = mkEl('body');
const themeNextInput = mkEl('input');
themeNextInput.value = '/dashboard/presets?tab=draft&result=ai-rejected&draft_id=9';
const mainEl = {
  querySelectorAll(sel) {
    if (sel.includes('.form-notice')) return [okNotice, warnNotice, errNotice, inlineCardNotice, keepModalCard];
    return [];
  },
};

let nativeNotifCalls = 0;
const replacedUrls = [];
const winListeners = {};

global.URL = URL;
global.location = { href: 'https://dashboard.example/dashboard/presets?tab=draft&result=ai-rejected&draft_id=9', pathname: '/dashboard/presets' };
global.history = {
  state: null,
  replaceState(st, t, url) { replacedUrls.push(url); },
};
global.window = {
  Notification: function () { nativeNotifCalls += 1; },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};
global.document = {
  body,
  documentElement: body,
  activeElement: null,
  getElementById(id) {
    if (id === 'main-content') return mainEl;
    if (id === 'dashboard-feedback-dialog') {
      return body.children.find((c) => c.id === id) || null;
    }
    return null;
  },
  querySelector(sel) {
    if (sel.includes('theme-switcher')) return themeNextInput;
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return mkEl(tag); },
  createElementNS(ns, tag) { return mkEl(tag); },
  addEventListener() {},
};

eval(scriptSrc);

const dlg = body.children.find((c) => c.id === 'dashboard-feedback-dialog');
function snapshot() {
  const shell = dlg.children[0];
  const head = shell.children[0];
  const dBody = shell.children[1];
  const foot = shell.children[2];
  return {
    open: dlg.open,
    className: dlg.className,
    role: dlg.getAttribute('role'),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    detailsHidden: dBody.children[1].hidden,
    details: dBody.children[1].children[0].children.map((li) => li.textContent),
    queueNote: foot.children[0].textContent,
    okLabel: foot.children[1].textContent,
  };
}

const steps = [];
steps.push(snapshot());
const okBtn = dlg.children[0].children[2].children[1];
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
steps.push(snapshot());
okBtn.trigger('click');
const closedAfterAll = !dlg.open;

console.log(JSON.stringify({
  nativeNotifCalls,
  steps,
  closedAfterAll,
  replacedUrls,
  themeNextAfter: themeNextInput.value,
  promotedFlags: [
    okNotice.hidden && okNotice.getAttribute('data-promoted-toast') === '1',
    warnNotice.hidden && warnNotice.getAttribute('data-promoted-toast') === '1',
    errNotice.hidden && errNotice.getAttribute('data-promoted-toast') === '1',
  ],
  keepCardStillVisible: !keepModalCard.hidden && keepModalCard.getAttribute('data-promoted-toast') === '1',
  inlineCardUntouched: !inlineCardNotice.hidden && inlineCardNotice.getAttribute('data-promoted-toast') === null,
}));
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTICE_TOAST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["nativeNotifCalls"], 0)
        self.assertEqual(len(out["steps"]), 4)
        # 1) success
        self.assertTrue(out["steps"][0]["open"])
        self.assertEqual(out["steps"][0]["className"], "feedback-dialog feedback-dialog--success")
        self.assertEqual(out["steps"][0]["role"], "dialog")
        self.assertEqual(out["steps"][0]["title"], "操作成功")
        self.assertEqual(out["steps"][0]["message"], "模型配置已保存并立即热生效。")
        self.assertEqual(out["steps"][0]["okLabel"], "下一条")
        # 2) warn
        self.assertEqual(out["steps"][1]["className"], "feedback-dialog feedback-dialog--warn")
        self.assertEqual(out["steps"][1]["title"], "操作提示")
        # 3) error with custom title + details
        self.assertEqual(out["steps"][2]["className"], "feedback-dialog feedback-dialog--error feedback-dialog--rich")
        self.assertEqual(out["steps"][2]["role"], "alertdialog")
        self.assertEqual(out["steps"][2]["title"], "AI 终审未通过")
        self.assertFalse(out["steps"][2]["detailsHidden"])
        self.assertEqual(out["steps"][2]["details"], ["包含隐私字段", "修改建议：删除学号后重试"])
        # 4) explicit data-feedback-modal card kept visible on page
        self.assertEqual(out["steps"][3]["title"], "模型连通测试成功")
        self.assertEqual(out["steps"][3]["details"], ["deepseek-chat · 耗时 412 ms"])
        self.assertEqual(out["steps"][3]["okLabel"], "知道了")
        self.assertTrue(out["closedAfterAll"])
        self.assertEqual(out["promotedFlags"], [True, True, True])
        self.assertTrue(out["keepCardStillVisible"])
        self.assertTrue(out["inlineCardUntouched"])
        # Transient result/draft_id params stripped while tab=draft preserved
        self.assertEqual(out["replacedUrls"], ["/dashboard/presets?tab=draft"])
        self.assertEqual(out["themeNextAfter"], "/dashboard/presets?tab=draft")

if __name__ == "__main__":
    unittest.main()
