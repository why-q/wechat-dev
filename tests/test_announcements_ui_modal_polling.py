from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from support_backend.dashboard_announcements import ANNOUNCEMENT_MODAL_SCRIPT
from support_backend.notifications import NOTIFICATION_SCRIPT

if __package__:
    from tests._announcements_ui_fixtures import (
        _AnnouncementModalScriptRuntimeTestsSupport,
    )
else:
    from _announcements_ui_fixtures import (
        _AnnouncementModalScriptRuntimeTestsSupport,
    )

class AnnouncementModalScriptRuntimeTestsModalPolling(_AnnouncementModalScriptRuntimeTestsSupport):
    def test_modal_script_self_polls_without_notif_bar_and_defers_popover_while_open(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute ANNOUNCEMENT_MODAL_SCRIPT self-poll test")
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function makeClassList(el) {
  return {
    add(...names) {
      const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
      names.forEach((n) => cur.add(n));
      el.className = Array.from(cur).join(' ');
    },
    remove(...names) {
      const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
      names.forEach((n) => cur.delete(n));
      el.className = Array.from(cur).join(' ');
    },
    contains(n) { return String(el.className || '').split(/\s+/).includes(n); },
    toggle(n, force) {
      const on = force === undefined ? !this.contains(n) : Boolean(force);
      if (on) this.add(n); else this.remove(n);
      return on;
    },
  };
}

function mkNode(tag, attrs) {
  const listeners = {};
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    attributes: Object.assign({}, attrs || {}),
    dataset: {},
    children: [],
    parentNode: null,
    id: (attrs && attrs.id) || '',
    className: (attrs && attrs.class) || '',
    textContent: '',
    title: '',
    hidden: Boolean(attrs && 'hidden' in attrs),
    open: false,
    get firstChild() { return this.children[0] || null; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'open') this.open = true; },
    removeAttribute(k) { delete this.attributes[k]; if (k === 'open') this.open = false; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload) { (listeners[ev] || []).forEach((fn) => fn(payload || { target: this })); },
    click() { this.dispatch('click', { target: this, preventDefault() {} }); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; },
    showModal() { this.open = true; this.attributes.open = ''; },
    close() { this.open = false; delete this.attributes.open; this.dispatch('close', { target: this }); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          const match = sel.startsWith('.') ? ch.classList.contains(sel.slice(1)) : (sel.startsWith('#') ? ch.id === sel.slice(1) : ch.tagName.toLowerCase() === sel.toLowerCase());
          if (match) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
  };
  node.classList = makeClassList(node);
  return node;
}

const nowDate = new Date();
const todayStr = String(nowDate.getFullYear()) + '-' + String(nowDate.getMonth() + 1).padStart(2, '0') + '-' + String(nowDate.getDate()).padStart(2, '0');

async function runCase(opts) {
  let fakeNow = 200000;
  const origNow = Date.now;
  Date.now = () => fakeNow;

  const body = mkNode('body');
  const btn = mkNode('button', {
    id: 'dashboard-ann-btn',
    class: 'ann-bell-btn',
    'data-feed-url': '/dashboard/announcements/feed',
    'data-read-url': '/dashboard/announcements/read',
    'data-status-url': '/dashboard/announcements/status',
    'data-unread': '0',
    'data-total': '1',
    'data-latest-seq': '1',
    'data-auto-open': '0',
    'data-user': 'lib_draft',
  });
  btn.focus = () => {};
  const dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot', hidden: '' });
  const pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover', hidden: '' });
  const popOpen = mkNode('button', { id: 'dashboard-ann-popover-open' });
  const popTitle = mkNode('span', { id: 'dashboard-ann-popover-title' });
  const popSub = mkNode('span', { id: 'dashboard-ann-popover-sub' });
  const popClose = mkNode('button', { id: 'dashboard-ann-popover-close' });
  popOpen.appendChild(popTitle); popOpen.appendChild(popSub);
  pop.appendChild(popOpen); pop.appendChild(popClose);
  body.appendChild(btn); body.appendChild(pop);
  const elems = {
    'dashboard-ann-btn': btn,
    'dashboard-ann-dot': dot,
    'dashboard-ann-popover': pop,
    'dashboard-ann-popover-open': popOpen,
    'dashboard-ann-popover-title': popTitle,
    'dashboard-ann-popover-sub': popSub,
    'dashboard-ann-popover-close': popClose,
  };
  if (opts.hasNotifBar) elems['dashboard-notif-bar'] = mkNode('div', { id: 'dashboard-notif-bar' });

  const storage = { 'library_dashboard_ann_daily_shown_v1:lib_draft': todayStr };
  const winListeners = {};
  const docListeners = {};
  const fetchCalls = [];
  let timerFn = null;
  let timerMs = null;

  global.AbortController = function() { this.signal = { aborted: false }; this.abort = () => {}; };
  global.window = {
    AbortController: global.AbortController,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/presets', pathname: '/dashboard/presets', search: '', hash: '' },
    history: { replaceState() {} },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
  };
  global.document = {
    body,
    hidden: false,
    contains() { return true; },
    getElementById(id) { return elems[id] || body.querySelector('#' + id); },
    createElement(tag) { return mkNode(tag); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = (fn, ms) => { timerFn = fn; timerMs = ms; return 1; };
  global.clearTimeout = () => {};
  let fIdx = 0;
  const responses = opts.responses || [];
  global.fetch = (url) => {
    fetchCalls.push(url);
    const resp = responses[fIdx++] || { total: 1, unread_count: 0, latest_seq: 1, latest_id: null, latest_title: '' };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(resp) });
  };

  eval(scriptSrc);
  async function flush() { for (let i = 0; i < 16; i++) await Promise.resolve(); }
  await flush();

  const res = await opts.run({
    btn, dot, pop, popTitle, popSub, body, storage, fetchCalls, winListeners, docListeners,
    getTimer: () => ({ fn: timerFn, ms: timerMs }),
    advanceNow: (ms) => { fakeNow += ms; },
    flush,
  });
  Date.now = origNow;
  return res;
}

(async () => {
  // Case 1: No #dashboard-notif-bar -> self-polls /dashboard/announcements/status on 5s timer & window.focus!
  const noNotifBar = await runCase({
    hasNotifBar: false,
    responses: [
      { total: 2, unread_count: 1, latest_seq: 2, latest_id: 22, latest_title: '编目部新规通知' },
      { total: 3, unread_count: 2, latest_seq: 3, latest_id: 33, latest_title: '二次窗口聚焦检测' },
    ],
    run: async ({ dot, pop, popTitle, popSub, fetchCalls, winListeners, getTimer, advanceNow, flush }) => {
      const firstTimer = getTimer();
      const beforePollDot = dot.hidden;
      if (firstTimer.fn) firstTimer.fn();
      await flush();
      const afterTimer = {
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        popTitle: popTitle.textContent,
        popSub: popSub.textContent,
        urls: fetchCalls.slice(),
      };
      advanceNow(2000);
      (winListeners['focus'] || []).forEach((fn) => fn());
      await flush();
      return {
        firstTimerMs: firstTimer.ms,
        beforePollDot,
        afterTimer,
        afterFocus: {
          dotHidden: dot.hidden,
          popHidden: pop.hidden,
          popTitle: popTitle.textContent,
          popSub: popSub.textContent,
          urls: fetchCalls.slice(),
        },
      };
    },
  });

  // Case 2: New announcement arrives while modal is open -> closing modal displays pending popover!
  const whileOpen = await runCase({
    hasNotifBar: true,
    responses: [
      { total: 1, unread_count: 0, latest_seq: 1, items: [{ announcement_id: 1, publish_seq: 1, title: '旧公告', content: '旧内容', is_pinned: false, is_unread: false, sender_name: '管理员', published_at_utc8: '2026-12-05 10:00' }] },
    ],
    run: async ({ btn, dot, pop, popTitle, popSub, body, winListeners, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      // New announcement arrives while modal is open
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 1, totalCount: 2, latestSeq: 2, hasNew: true, latestTitle: '弹窗期间新公告', latestId: 2 },
      });
      const duringOpen = { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden };
      dlg.close();
      const afterClose = { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden, popTitle: popTitle.textContent, popSub: popSub.textContent };
      return { duringOpen, afterClose };
    },
  });

  // Case 3: Cross-tab state sync via localStorage updates inactive/active sibling tab immediately!
  const crossTab = await runCase({
    hasNotifBar: true,
    run: async ({ dot, pop, popTitle, popSub, storage, winListeners }) => {
      const key = 'library_dashboard_ann_state_v1:lib_draft';
      const val = JSON.stringify({ unreadCount: 1, totalCount: 2, latestSeq: 2, latestTitle: '跨标签即时弹窗', latestId: 99 });
      storage[key] = val;
      global.window.dispatchEvent({ type: 'storage', key, newValue: val });
      return { dotHidden: dot.hidden, popHidden: pop.hidden, popTitle: popTitle.textContent, popSub: popSub.textContent };
    },
  });

  console.log(JSON.stringify({ noNotifBar, whileOpen, crossTab }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=ANNOUNCEMENT_MODAL_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        nb = out["noNotifBar"]
        self.assertEqual(nb["firstTimerMs"], 5000)
        self.assertTrue(nb["beforePollDot"])
        self.assertFalse(nb["afterTimer"]["dotHidden"])
        self.assertFalse(nb["afterTimer"]["popHidden"])
        self.assertEqual(nb["afterTimer"]["popTitle"], "有新的公告")
        self.assertEqual(nb["afterTimer"]["popSub"], "编目部新规通知")
        self.assertEqual(nb["afterTimer"]["urls"], ["/dashboard/announcements/status"])
        self.assertEqual(nb["afterFocus"]["popTitle"], "有 2 条新公告")
        self.assertEqual(nb["afterFocus"]["popSub"], "二次窗口聚焦检测")
        self.assertEqual(nb["afterFocus"]["urls"], ["/dashboard/announcements/status", "/dashboard/announcements/status"])

        wo = out["whileOpen"]
        self.assertTrue(wo["duringOpen"]["dlgOpen"])
        self.assertFalse(wo["duringOpen"]["dotHidden"])
        self.assertTrue(wo["duringOpen"]["popHidden"])
        self.assertFalse(wo["afterClose"]["dlgOpen"])
        self.assertFalse(wo["afterClose"]["popHidden"])
        self.assertEqual(wo["afterClose"]["popTitle"], "有新的公告")
        self.assertEqual(wo["afterClose"]["popSub"], "弹窗期间新公告")

        ct = out["crossTab"]
        self.assertFalse(ct["dotHidden"])
        self.assertFalse(ct["popHidden"])
        self.assertEqual(ct["popTitle"], "有新的公告")
        self.assertEqual(ct["popSub"], "跨标签即时弹窗")

    def test_closing_opened_announcement_never_resurrects_dot_or_popover_on_stale_polls(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute announcement read-sync regression tests")

        harness = r"""
const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));

function makeClassList(el) {
  return {
    add(...names) { const s = new Set(String(el.className || '').split(/\s+/).filter(Boolean)); names.forEach((n) => s.add(n)); el.className = [...s].join(' '); },
    remove(...names) { const s = new Set(String(el.className || '').split(/\s+/).filter(Boolean)); names.forEach((n) => s.delete(n)); el.className = [...s].join(' '); },
    contains(n) { return String(el.className || '').split(/\s+/).includes(n); },
    toggle(n, f) { const on = f === undefined ? !this.contains(n) : Boolean(f); if (on) this.add(n); else this.remove(n); return on; },
  };
}

function mkNode(tag, attrs) {
  const listeners = {};
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    attributes: Object.assign({}, attrs || {}),
    dataset: {}, children: [], parentNode: null,
    id: (attrs && attrs.id) || '', className: (attrs && attrs.class) || '',
    textContent: '', title: '', hidden: Boolean(attrs && 'hidden' in attrs), open: false,
    get firstChild() { return this.children[0] || null; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'open') this.open = true; },
    removeAttribute(k) { delete this.attributes[k]; if (k === 'open') this.open = false; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, p) { (listeners[ev] || []).forEach((fn) => fn(p || { target: this, preventDefault() {} })); },
    click() { this.dispatch('click', { target: this, preventDefault() {} }); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; },
    showModal() { this.open = true; this.attributes.open = ''; },
    close() { this.open = false; delete this.attributes.open; this.dispatch('close', { target: this }); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          const m = sel.startsWith('.') ? ch.classList.contains(sel.slice(1)) : (sel.startsWith('#') ? ch.id === sel.slice(1) : ch.tagName.toLowerCase() === sel.toLowerCase());
          if (m) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
  };
  node.classList = makeClassList(node);
  return node;
}

async function runCombined(opts) {
  const storage = Object.assign({}, opts.storage || {});
  const session = opts.session || new Map();
  const body = mkNode('body');
  const bar = mkNode('div', { id: 'dashboard-notif-bar', 'data-poll-url': '/dashboard/notifications/poll', 'data-initial-open': '0', 'data-initial-emergency': '0' });
  const toasts = mkNode('div', { id: 'dashboard-notif-toasts' });
  const btn = mkNode('button', {
    id: 'dashboard-ann-btn', class: opts.unread > 0 ? 'ann-bell-btn is-unread' : 'ann-bell-btn',
    'data-feed-url': '/dashboard/announcements/feed', 'data-read-url': '/dashboard/announcements/read',
    'data-status-url': '/dashboard/announcements/status',
    'data-unread': String(opts.unread || 0), 'data-total': String(opts.total || 1),
    'data-latest-seq': String(opts.latestSeq || 5), 'data-auto-open': opts.autoOpen ? '1' : '0',
    'data-user': opts.user || 'lib_alice',
  });
  btn.focus = () => {};
  const dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot' });
  dot.hidden = !(opts.unread > 0);
  const pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover', hidden: '' });
  const popOpen = mkNode('button', { id: 'dashboard-ann-popover-open' });
  const popTitle = mkNode('span', { id: 'dashboard-ann-popover-title' });
  const popSub = mkNode('span', { id: 'dashboard-ann-popover-sub' });
  const popClose = mkNode('button', { id: 'dashboard-ann-popover-close' });
  popOpen.appendChild(popTitle); popOpen.appendChild(popSub);
  pop.appendChild(popOpen); pop.appendChild(popClose);
  body.appendChild(bar); body.appendChild(toasts); body.appendChild(btn); body.appendChild(pop);
  const elems = {
    'dashboard-notif-bar': bar, 'dashboard-notif-toasts': toasts,
    'dashboard-ann-btn': btn, 'dashboard-ann-dot': dot,
    'dashboard-ann-popover': pop, 'dashboard-ann-popover-open': popOpen,
    'dashboard-ann-popover-title': popTitle, 'dashboard-ann-popover-sub': popSub,
    'dashboard-ann-popover-close': popClose,
  };
  const winListeners = {}, docListeners = {};
  global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
  global.AbortController = function() { this.signal = { aborted: false }; this.abort = () => { this.signal.aborted = true; }; };
  global.window = {
    AbortController: global.AbortController,
    CustomEvent: global.CustomEvent,
    isSecureContext: true,
    sessionStorage: {
      getItem: (key) => session.get(key) || null,
      setItem: (key, value) => session.set(key, value),
      removeItem: (key) => session.delete(key),
    },
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', search: '', hash: '' },
    history: { replaceState() {} },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
  };
  global.document = {
    body, hidden: false, title: '工作台',
    contains() { return true; },
    getElementById(id) { return elems[id] || body.querySelector('#' + id); },
    querySelector() { return null; },
    createElement(tag) { return mkNode(tag); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  const pendingFetches = [];
  global.fetch = (url, fetchOpts) => new Promise((resolve, reject) => {
    pendingFetches.push({ url, method: (fetchOpts && fetchOpts.method) || 'GET', opts: fetchOpts || {}, resolve, reject });
  });

  eval(payload.notif);
  eval(payload.ann);

  const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
  return await opts.run({ btn, dot, pop, popOpen, popTitle, popSub, body, storage, pendingFetches, winListeners, flush });
}

(async () => {
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const seenAlice = { 'library_dashboard_ann_daily_shown_v1:lib_alice': today };

  // 1) Page-load auto-open where initial /notifications/poll resolves AFTER /feed + POST /read with stale unread_count=1
  const autoOpenStalePoll = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '4' }, seenAlice),
    run: async ({ btn, dot, pop, body, storage, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_has_more: false,
        announcement_items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content_preview: '内容', published_hm: '09:00' }],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return {
        dlgOpen: dlg.open,
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        btnUnread: btn.getAttribute('data-unread'),
        btnIsUnread: btn.classList.contains('is-unread'),
        sharedState: JSON.parse(storage['library_dashboard_ann_state_v1:lib_alice'] || '{}'),
      };
    },
  });

  // 2) Focus+click collision (clicking popover in unfocused window or desktop notification click)
  const focusClickRace = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, popOpen, body, pendingFetches, winListeners, flush }) => {
      pendingFetches.shift().resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const origNow = Date.now;
      Date.now = () => origNow() + 3000;
      (winListeners['focus'] || []).forEach((fn) => fn());
      popOpen.click();
      Date.now = origNow;
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // 3) User closes modal while POST /read is still in flight (after poll already dispatched hasNew=true for same seq 5)
  const closeBeforeReadAck = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '4' }, seenAlice),
    run: async ({ dot, pop, body, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content_preview: '内容', published_hm: '09:00' }],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      const immediatelyOnClose = { dotHidden: dot.hidden, popHidden: pop.hidden };
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      return { immediatelyOnClose, afterAck: { dotHidden: dot.hidden, popHidden: pop.hidden }, keepalive: Boolean(readReq.opts.keepalive) };
    },
  });

  // 4) Cross-tab stale STATE_KEY echo + sibling tab receiving READ_SEQ_KEY ignores subsequent stale poll
  const crossTabStale = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ dot, pop, storage, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      // Another tab marked seq 5 read
      const rKey = 'library_dashboard_ann_read_seq_v1:lib_alice';
      storage[rKey] = '5';
      global.window.dispatchEvent({ type: 'storage', key: rKey, newValue: '5' });
      // Then our own in-flight poll resolves with stale unread_count=1 for seq 5
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      // And a stale STATE_KEY broadcast for seq 5 also arrives
      const sKey = 'library_dashboard_ann_state_v1:lib_alice';
      const staleVal = JSON.stringify({ unreadCount: 1, totalCount: 2, latestSeq: 5, latestTitle: '新公告', latestId: 5 });
      storage[sKey] = staleVal;
      global.window.dispatchEvent({ type: 'storage', key: sKey, newValue: staleVal });
      await flush();
      return { dotHidden: dot.hidden, popHidden: pop.hidden };
    },
  });

  // 5) Paired positive check: genuinely newer announcement #6 arriving while modal is open for #5 STILL shows dot & popover on close!
  const newerWhileOpenPositive = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, popSub, body, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '旧公告5', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      // Brand new announcement #6 arrives while modal showing #5 is still open!
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 6, announcement_has_more: false,
        announcement_items: [{ announcement_id: 6, publish_seq: 6, title: '更新公告6', content_preview: '新内容', published_hm: '09:05' }],
        announcement_unread_count: 1, announcement_total_count: 3,
        announcement_latest_id: 6, announcement_latest_title: '更新公告6',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return { dotHidden: dot.hidden, popHidden: pop.hidden, popSub: popSub.textContent, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // 6) Paired positive check: failed POST /read restores red dot (does not falsely suppress unread)
  const interrupted = new Map();
  const failedReadRestoresDot = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    session: interrupted,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, body, pendingFetches, flush }) => {
      pendingFetches.shift().resolve({ ok: true, status: 200, json: async () => ({ open_count: 0, emergency_count: 0, latest_id: 0, items: [], announcement_latest_seq: 5, announcement_items: [], announcement_unread_count: 1, announcement_total_count: 2 }) });
      await flush();
      btn.click();
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: false, status: 500, json: async () => ({}) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const failure = dlg.querySelector('.ann-modal-meta').textContent;
      dlg.close();
      await flush();
      return { failure, dotHidden: dot.hidden, popHidden: pop.hidden, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // Refresh a real failed receipt. Never confirm a different account or a later publication.
  const refresh = (user, session, latestSeq) => runCombined({
    user, unread: 1, latestSeq, session,
    storage: { ['library_dashboard_ann_daily_shown_v1:' + user]: today },
    run: async ({ dot, pop, popSub, pendingFetches, flush }) => {
      const req = pendingFetches.find((f) => f.url.endsWith('/announcements/read'));
      const popupBeforeReply = !pop.hidden;
      if (req) {
        req.resolve({ ok: true, json: async () => ({ ok: true, last_read_seq: 5, latest_seq: latestSeq,
          unread_count: latestSeq > 5 ? 1 : 0, latest_title: '重新发布' }) });
        await flush();
      }
      return { body: req && req.opts.body, popupBeforeReply, dot: !dot.hidden, popup: !pop.hidden, title: popSub.textContent };
    },
  });
  const otherAccount = await refresh('lib_bob', interrupted, 5);
  const resent = await refresh('lib_alice', new Map(interrupted), 6);
  const recovered = await refresh('lib_alice', interrupted, 5);
  const later = await refresh('lib_alice', interrupted, 6);

  console.log(JSON.stringify({
    otherAccount, resent, recovered, later,
    autoOpenStalePoll,
    focusClickRace,
    closeBeforeReadAck,
    crossTabStale,
    newerWhileOpenPositive,
    failedReadRestoresDot,
  }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps({"notif": NOTIFICATION_SCRIPT, "ann": ANNOUNCEMENT_MODAL_SCRIPT}),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        r1 = out["autoOpenStalePoll"]
        self.assertFalse(r1["dlgOpen"])
        self.assertTrue(r1["dotHidden"])
        self.assertTrue(r1["popHidden"])
        self.assertEqual(r1["btnUnread"], "0")
        self.assertFalse(r1["btnIsUnread"])
        self.assertEqual(r1["sharedState"].get("unreadCount"), 0)

        r2 = out["focusClickRace"]
        self.assertFalse(r2["dlgOpen"])
        self.assertTrue(r2["dotHidden"])
        self.assertTrue(r2["popHidden"])
        self.assertEqual(r2["btnUnread"], "0")

        r3 = out["closeBeforeReadAck"]
        self.assertTrue(r3["immediatelyOnClose"]["dotHidden"])
        self.assertTrue(r3["immediatelyOnClose"]["popHidden"])
        self.assertTrue(r3["afterAck"]["dotHidden"])
        self.assertTrue(r3["afterAck"]["popHidden"])
        self.assertTrue(r3["keepalive"])

        r4 = out["crossTabStale"]
        self.assertTrue(r4["dotHidden"])
        self.assertTrue(r4["popHidden"])

        r5 = out["newerWhileOpenPositive"]
        self.assertFalse(r5["dotHidden"])
        self.assertFalse(r5["popHidden"])
        self.assertEqual(r5["popSub"], "更新公告6")
        self.assertEqual(r5["btnUnread"], "1")

        r6 = out["failedReadRestoresDot"]
        self.assertFalse(r6["dotHidden"])
        self.assertTrue(r6["popHidden"])
        self.assertEqual(r6["btnUnread"], "1")
        self.assertIn("已读状态未保存", r6["failure"])
        self.assertNotIn("body", out["otherAccount"])
        self.assertTrue(out["otherAccount"]["popup"])
        self.assertEqual(out["recovered"]["body"], "publish_seqs=5")
        self.assertFalse(out["recovered"]["popupBeforeReply"])
        self.assertFalse(out["recovered"]["dot"])
        self.assertFalse(out["recovered"]["popup"])
        self.assertEqual(out["resent"]["body"], "publish_seqs=5")
        self.assertTrue(out["resent"]["popup"])
        self.assertEqual(out["resent"]["title"], "重新发布")
        self.assertNotIn("body", out["later"])
        self.assertTrue(out["later"]["popup"])

if __name__ == "__main__":
    unittest.main()
