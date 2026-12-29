from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from support_backend.notifications import NOTIFICATION_SCRIPT

if __package__:
    from tests._announcements_core_fixtures import (
        _AnnouncementNotificationHelperAndJsTestsSupport,
    )
else:
    from _announcements_core_fixtures import (
        _AnnouncementNotificationHelperAndJsTestsSupport,
    )

class AnnouncementNotificationHelperAndJsTestsNotificationReadState(_AnnouncementNotificationHelperAndJsTestsSupport):
    def test_notification_client_js_unread_state_and_modal_open_on_toast_click(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT modal/unread test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runModalScenario(hasAnnBtn, responses) {
  const storage = {
    library_dashboard_notif_cursor_v1: '0',
    library_dashboard_notif_announcement_cursor_v1: '5',
  };
  const fetchedUrls = [];
  const stateEvents = [];
  const openEvents = [];
  const navUrls = [];
  const createdLinks = [];
  const nativeNotifs = [];
  let respIdx = 0;
  let scheduled = null;

  function mkEl(tag, attrs) {
    const listeners = {};
    return {
      tagName: String(tag || 'div').toUpperCase(),
      attributes: Object.assign({}, attrs || {}),
      children: [],
      parentNode: null,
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
      addEventListener(ev, fn) { listeners[ev] = fn; },
      trigger(ev, arg) { if (listeners[ev]) listeners[ev](arg); },
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) {
        const i = this.children.indexOf(c);
        if (i >= 0) this.children.splice(i, 1);
        c.parentNode = null;
      },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const toastBox = mkEl('div');
  const bar = mkEl('div', {
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl('button'),
    'dashboard-notif-label': mkEl('span'),
    'dashboard-notif-test': mkEl('button'),
    'dashboard-notif-toasts': toastBox,
  };
  if (hasAnnBtn) {
    elems['dashboard-ann-btn'] = mkEl('button');
  }

  function FakeNotif(title, nOpts) {
    this.title = title;
    this.opts = nOpts;
    this.closed = false;
    this.close = () => { this.closed = true; };
    nativeNotifs.push(this);
  }
  FakeNotif.permission = 'granted';
  FakeNotif.requestPermission = () => Promise.resolve('granted');

  global.CustomEvent = function(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  };
  const loc = {
    _href: 'https://dashboard.example/dashboard/librarian',
    get href() { return this._href; },
    set href(v) { this._href = v; navUrls.push(v); },
    pathname: '/dashboard/librarian',
    hash: '',
  };
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: loc,
    addEventListener() {},
    dispatchEvent(ev) {
      if (!ev) return;
      if (ev.type === 'dashboard:announcement-state') stateEvents.push(ev.detail);
      if (ev.type === 'dashboard:open-announcements') openEvents.push(ev.detail);
    },
    focus() {},
  };
  global.document = {
    title: 'Librarian',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl('span'); },
    createElement(tag) {
      const el = mkEl(tag);
      if (tag === 'a') createdLinks.push(el);
      return el;
    },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    const payload = responses[respIdx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }

  return (async () => {
    await flush();
    while (respIdx < responses.length && scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      await flush();
    }
    const toastCountBeforeClick = toastBox.children.length;
    const toastBadges = toastBox.children.map((card) => {
      const head = card.children[0];
      return head && head.children[0] ? head.children[0].textContent : '';
    });
    const nativeTitles = nativeNotifs.map((n) => n.title);
    const linkTexts = createdLinks.map((a) => a.textContent);
    createdLinks.forEach((a) => {
      a.trigger('click', { preventDefault() {} });
    });
    const toastCountAfterClick = toastBox.children.length;
    if (nativeNotifs.length && typeof nativeNotifs[0].onclick === 'function') {
      nativeNotifs[0].onclick();
    }
    return {
      fetchedUrls,
      stateEvents,
      openEvents,
      navUrls,
      linkTexts,
      toastBadges,
      nativeTitles,
      toastCountBeforeClick,
      toastCountAfterClick,
    };
  })();
}

(async () => {
  const librarian = await runModalScenario(true, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: 2, announcement_total_count: 4,
      announcement_items: [{
        announcement_id: 42, publish_seq: 6, title: '馆员弹窗公告',
        content_preview: '点击 toast 直接打开弹窗',
        is_pinned: false, send_count: 2, is_resent: true,
        sender_name: '管理员', published_hm: '09:30',
        target_url: '/dashboard/announcements#announcement-42',
      }],
    },
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: '0', announcement_total_count: '4',
      announcement_items: [],
    },
  ]);

  const admin = await runModalScenario(false, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      announcement_latest_seq: 6, announcement_has_more: false,
      announcement_unread_count: 1, announcement_total_count: 4,
      announcement_items: [{
        announcement_id: 42, publish_seq: 6, title: '管理员跳页公告',
        content_preview: '无 bell 按钮则保留原跳转行为',
        is_pinned: false, send_count: 1, is_resent: false,
        sender_name: '管理员', published_hm: '09:30',
        target_url: '/dashboard/announcements#announcement-42',
      }],
    },
  ]);

  console.log(JSON.stringify({ librarian, admin }));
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

        lib = out["librarian"]
        self.assertEqual(
            lib["stateEvents"],
            [
                {
                    "unreadCount": 2,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": True,
                    "latestTitle": "馆员弹窗公告",
                    "latestId": 42,
                },
                {
                    "unreadCount": 0,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": False,
                    "latestTitle": "",
                    "latestId": None,
                },
            ],
        )
        self.assertEqual(lib["linkTexts"], ["查看公告 →"])
        self.assertEqual(lib["toastBadges"], ["新公告"])
        self.assertEqual(lib["nativeTitles"], ["【管理员公告】馆员弹窗公告"])
        self.assertEqual(lib["toastCountBeforeClick"], 1)
        self.assertEqual(lib["toastCountAfterClick"], 0)
        self.assertEqual(lib["navUrls"], [])
        self.assertEqual(lib["openEvents"], [{"focusId": 42}, {"focusId": 42}])

        adm = out["admin"]
        self.assertEqual(
            adm["stateEvents"],
            [
                {
                    "unreadCount": 1,
                    "totalCount": 4,
                    "latestSeq": 6,
                    "hasNew": True,
                    "latestTitle": "管理员跳页公告",
                    "latestId": 42,
                }
            ],
        )
        self.assertEqual(adm["linkTexts"], ["查看公告板 →"])
        self.assertEqual(adm["openEvents"], [])
        self.assertEqual(
            adm["navUrls"],
            [
                "https://dashboard.example/dashboard/announcements#announcement-42",
                "https://dashboard.example/dashboard/announcements#announcement-42",
            ],
        )

    def test_notification_client_js_wakes_on_focus_visibility_and_propagates_latest_meta(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT focus/visibility test")
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  return {
    tagName: String(tag || 'div').toUpperCase(),
    textContent: '',
    hidden: false,
    disabled: false,
    title: '',
    className: '',
    children: [],
    parentNode: null,
    classList: { toggle() {}, add() {}, remove() {} },
    getAttribute(k) { return attrs[k] !== undefined ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    querySelectorAll() { return []; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
  };
}

let fakeNow = 100000;
const origNow = Date.now;
Date.now = () => fakeNow;

const bar = mkEl('div');
bar.setAttribute('data-poll-url', '/dashboard/notifications/poll');
bar.setAttribute('data-icon-url', '/icon.png');
bar.setAttribute('data-initial-open', '0');
bar.setAttribute('data-initial-emergency', '0');
const elems = {
  'dashboard-notif-bar': bar,
  'dashboard-notif-toggle': mkEl('button'),
  'dashboard-notif-label': mkEl('span'),
  'dashboard-notif-test': mkEl('button'),
  'dashboard-notif-levels': mkEl('div'),
  'dashboard-notif-toasts': mkEl('div'),
  'dashboard-ann-btn': mkEl('button'),
};
const storage = {
  library_dashboard_notif_cursor_v1: '0',
  library_dashboard_notif_announcement_cursor_v1: '5',
};
const winListeners = {};
const docListeners = {};
const stateEvents = [];
const scheduledDelays = [];
const fetchedUrls = [];
let scheduledFn = null;

function FakeNotification() {}
FakeNotification.permission = 'default';
global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
global.window = {
  Notification: FakeNotification,
  isSecureContext: true,
  localStorage: {
    getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
    setItem(k, v) { storage[k] = String(v); },
    removeItem(k) { delete storage[k]; },
  },
  location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) {
    if (ev && ev.type === 'dashboard:announcement-state') stateEvents.push(ev.detail);
    (winListeners[ev.type] || []).forEach((fn) => fn(ev));
  },
  focus() {},
};
global.document = {
  title: 'Librarian',
  hidden: false,
  getElementById(id) { return elems[id] || null; },
  querySelector() { return mkEl('span'); },
  createElement(tag) { return mkEl(tag); },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};
global.setTimeout = (fn, ms) => {
  if (ms === 5000 || ms === 10000 || ms === 15000 || ms === 20000) {
    scheduledDelays.push(ms);
    scheduledFn = fn;
  }
  return scheduledDelays.length;
};
global.clearTimeout = () => {};

const responses = [
  // Poll 1: initial load while visible -> seq=5, unread=0
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 5, announcement_has_more: false, announcement_unread_count: 0, announcement_total_count: 5, announcement_items: [] },
  // Poll 2: after window.focus (2s later) -> admin published seq=6 while user was in admin window!
  {
    latest_id: 0, open_count: 0, emergency_count: 0, items: [],
    announcement_latest_seq: 6, announcement_has_more: false,
    announcement_unread_count: 1, announcement_total_count: 6,
    announcement_latest_title: '窗口切换后新公告', announcement_latest_id: 60,
    announcement_items: [{
      announcement_id: 60, publish_seq: 6, title: '窗口切换后新公告',
      content_preview: '内容', is_pinned: false, send_count: 1, is_resent: false,
      sender_name: '管理员', published_hm: '15:30', target_url: '/dashboard/announcements#announcement-60',
    }],
  },
  // Poll 3: background poll while hidden -> schedules 15s hidden timer; then visibilitychange within 500ms must reschedule to 5s!
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 6, announcement_has_more: false, announcement_unread_count: 1, announcement_total_count: 6, announcement_latest_title: '窗口切换后新公告', announcement_latest_id: 60, announcement_items: [] },
  // Poll 4: visibilitychange >1s later with cursor already bumped by another tab (announcement_items=[]) still propagates announcement_latest_title/id!
  { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 7, announcement_has_more: false, announcement_unread_count: 2, announcement_total_count: 7, announcement_latest_title: '跨标签同步标题', announcement_latest_id: 70, announcement_items: [] },
];
let idx = 0;
global.fetch = (url) => {
  fetchedUrls.push(url);
  const payload = responses[idx++];
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
};

eval(scriptSrc);

async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }

(async () => {
  await flush();
  const delayAfterPoll1 = scheduledDelays[scheduledDelays.length - 1];

  // User returns to librarian window 2s later via window.focus -> must poll immediately!
  fakeNow += 2000;
  (winListeners['focus'] || []).forEach((fn) => fn());
  await flush();
  const countAfterFocus = fetchedUrls.length;

  // Tab hides and a background poll runs -> schedules 15000ms timer
  global.document.hidden = true;
  fakeNow += 15000;
  const bgFn = scheduledFn;
  scheduledFn = null;
  if (bgFn) bgFn();
  await flush();
  const delayWhileHidden = scheduledDelays[scheduledDelays.length - 1];

  // Tab returns 500ms later (<=1000ms debounce): must NOT leave 15000ms timer armed; must reschedule to 5000ms!
  global.document.hidden = false;
  fakeNow += 500;
  (docListeners['visibilitychange'] || []).forEach((fn) => fn());
  await flush();
  const delayAfterQuickReturn = scheduledDelays[scheduledDelays.length - 1];

  // Tab returns 1500ms later (>1000ms debounce) -> polls immediately & propagates fallback title/id even when announcement_items=[]
  fakeNow += 1500;
  (docListeners['visibilitychange'] || []).forEach((fn) => fn());
  await flush();

  Date.now = origNow;
  console.log(JSON.stringify({
    delayAfterPoll1,
    countAfterFocus,
    delayWhileHidden,
    delayAfterQuickReturn,
    totalFetches: fetchedUrls.length,
    stateEvents,
  }));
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
        self.assertEqual(out["delayAfterPoll1"], 5000)
        self.assertEqual(out["countAfterFocus"], 2)
        self.assertEqual(out["delayWhileHidden"], 15000)
        self.assertEqual(out["delayAfterQuickReturn"], 5000)
        self.assertEqual(out["totalFetches"], 4)
        self.assertEqual(out["stateEvents"][-1]["latestTitle"], "跨标签同步标题")
        self.assertEqual(out["stateEvents"][-1]["latestId"], 70)
        self.assertEqual(out["stateEvents"][-1]["unreadCount"], 2)

if __name__ == "__main__":
    unittest.main()
