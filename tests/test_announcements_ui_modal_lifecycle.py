from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from support_backend.dashboard_announcements import ANNOUNCEMENT_MODAL_SCRIPT

if __package__:
    from tests._announcements_ui_fixtures import (
        _AnnouncementModalScriptRuntimeTestsSupport,
    )
else:
    from _announcements_ui_fixtures import (
        _AnnouncementModalScriptRuntimeTestsSupport,
    )

class AnnouncementModalScriptRuntimeTests(_AnnouncementModalScriptRuntimeTestsSupport):
    def test_modal_script_lifecycle_xss_auto_open_events_sync_and_retry(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute ANNOUNCEMENT_MODAL_SCRIPT runtime tests")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(cfg) {
  const storage = Object.assign({}, cfg.storage || {});
  const fetchCalls = [];
  const replaceCalls = [];
  const winListeners = {};
  let innerHtmlAssignments = 0;
  let btnFocused = 0;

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
      contains(n) {
        return String(el.className || '').split(/\s+/).includes(n);
      },
      toggle(n, force) {
        const has = this.contains(n);
        const on = force === undefined ? !has : Boolean(force);
        if (on) this.add(n);
        else this.remove(n);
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
      title: (attrs && attrs.title) || '',
      hidden: Boolean(attrs && 'hidden' in attrs),
      open: false,
      scrolledIntoView: null,
      get firstChild() { return this.children[0] || null; },
      get innerHTML() { return ''; },
      set innerHTML(_v) { innerHtmlAssignments += 1; },
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
      setAttribute(k, v) {
        const sv = String(v);
        this.attributes[k] = sv;
        if (k === 'id') this.id = sv;
        if (k === 'class') this.className = sv;
        if (k === 'open') this.open = true;
      },
      removeAttribute(k) {
        delete this.attributes[k];
        if (k === 'open') this.open = false;
      },
      addEventListener(ev, fn) {
        if (!listeners[ev]) listeners[ev] = [];
        listeners[ev].push(fn);
      },
      dispatch(ev, payload) {
        (listeners[ev] || []).forEach((fn) => fn(payload || { target: this, preventDefault() {} }));
      },
      click() { this.dispatch('click', { target: this, preventDefault() {} }); },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const i = this.children.indexOf(child);
        if (i >= 0) {
          this.children.splice(i, 1);
          child.parentNode = null;
        }
        return child;
      },
      showModal() { this.open = true; this.attributes.open = ''; },
      close() {
        this.open = false;
        delete this.attributes.open;
        this.dispatch('close', { target: this });
      },
      scrollIntoView(arg) { this.scrolledIntoView = arg || true; },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const out = [];
        const walk = (n) => {
          for (const ch of n.children) {
            let match = false;
            if (sel.startsWith('.')) {
              match = ch.classList.contains(sel.slice(1));
            } else if (sel.startsWith('#')) {
              match = ch.id === sel.slice(1);
            } else {
              match = ch.tagName.toLowerCase() === sel.toLowerCase();
            }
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

  const body = mkNode('body');
  const elems = {};
  let btn = null;
  let dot = null;
  let pop = null;
  let popOpen = null;
  let popClose = null;
  let popTitle = null;
  let popSub = null;
  if (!cfg.noButton) {
    const unread = cfg.unread !== undefined ? cfg.unread : 0;
    const total = cfg.total !== undefined ? cfg.total : 0;
    const seq = cfg.latestSeq !== undefined ? cfg.latestSeq : 0;
    const autoOpen = cfg.autoOpen ? '1' : '0';
    const user = cfg.user !== undefined ? cfg.user : 'lib_zhang';
    btn = mkNode('button', {
      id: 'dashboard-ann-btn',
      class: unread > 0 ? 'ann-bell-btn is-unread' : 'ann-bell-btn',
      'data-feed-url': '/dashboard/announcements/feed',
      'data-read-url': '/dashboard/announcements/read',
      'data-unread': String(unread),
      'data-total': String(total),
      'data-latest-seq': String(seq),
      'data-auto-open': autoOpen,
      'data-user': user,
      'aria-label': unread > 0 ? ('查看公告（' + unread + ' 条未读）') : '查看公告',
    });
    btn.focus = () => { btnFocused += 1; };
    dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot' });
    dot.hidden = unread <= 0;
    btn.appendChild(dot);
    pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover' });
    pop.hidden = true;
    popOpen = mkNode('button', { id: 'dashboard-ann-popover-open', class: 'ann-bell-popover-main' });
    popTitle = mkNode('span', { id: 'dashboard-ann-popover-title', class: 'ann-bell-popover-title' });
    popTitle.textContent = '有新的公告';
    popSub = mkNode('span', { id: 'dashboard-ann-popover-sub', class: 'ann-bell-popover-sub' });
    popSub.textContent = '点击查看最新公告';
    popOpen.appendChild(popTitle);
    popOpen.appendChild(popSub);
    popClose = mkNode('button', { id: 'dashboard-ann-popover-close', class: 'ann-bell-popover-close' });
    pop.appendChild(popOpen);
    pop.appendChild(popClose);
    body.appendChild(btn);
    body.appendChild(pop);
    elems['dashboard-ann-btn'] = btn;
    elems['dashboard-ann-dot'] = dot;
    elems['dashboard-ann-popover'] = pop;
    elems['dashboard-ann-popover-open'] = popOpen;
    elems['dashboard-ann-popover-close'] = popClose;
    elems['dashboard-ann-popover-title'] = popTitle;
    elems['dashboard-ann-popover-sub'] = popSub;
  }

  const locUrl = new URL(cfg.url || 'https://dashboard.example/dashboard/librarian');
  global.AbortController = function() {
    this.signal = { aborted: false };
    this.abort = () => { this.signal.aborted = true; };
  };
  global.window = {
    AbortController: global.AbortController,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: {
      href: locUrl.toString(),
      pathname: locUrl.pathname,
      search: locUrl.search,
      hash: locUrl.hash,
    },
    history: {
      replaceState(_st, _t, nextUrl) { replaceCalls.push(nextUrl); },
    },
    addEventListener(ev, fn) {
      if (!winListeners[ev]) winListeners[ev] = [];
      winListeners[ev].push(fn);
    },
    dispatchEvent(ev) {
      (winListeners[ev.type] || []).forEach((fn) => fn(ev));
    },
  };
  global.document = {
    body,
    contains(el) {
      let p = el;
      while (p) { if (p === body) return true; p = p.parentNode; }
      return false;
    },
    getElementById(id) {
      if (elems[id]) return elems[id];
      return body.querySelector('#' + id);
    },
    createElement(tag) { return mkNode(tag); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};
  let fetchIdx = 0;
  const fetchHandlers = cfg.fetchHandlers || [];
  global.fetch = (url, opts) => {
    fetchCalls.push({ url, method: (opts && opts.method) || 'GET', opts: opts || {} });
    const handler = fetchHandlers[fetchIdx++];
    if (!handler) return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ items: [], total: 0, unread_count: 0, latest_seq: 0 }) });
    if (handler.reject) return Promise.reject(new Error(handler.reject));
    return Promise.resolve({
      ok: handler.ok !== undefined ? handler.ok : true,
      status: handler.status || 200,
      json: () => Promise.resolve(handler.json || {}),
    });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 16; i++) await Promise.resolve();
  }

  return (async () => {
    await flush();
    if (cfg.run) {
      await cfg.run({ btn, dot, pop, popOpen, popClose, popTitle, popSub, body, storage, winListeners, fetchCalls, flush });
      await flush();
    }
    const dlg = body.querySelector('#dashboard-ann-dialog');
    const items = dlg ? dlg.querySelectorAll('.ann-modal-item').map((li) => ({
      id: li.getAttribute('data-ann-id'),
      open: li.open,
      cls: li.className,
      focused: li.classList.contains('is-focused'),
      scrolled: li.scrolledIntoView,
      title: (li.querySelector('.ann-modal-item-title') || {}).textContent || '',
      meta: (li.querySelector('.ann-modal-item-meta') || {}).textContent || '',
      body: (li.querySelector('.ann-modal-item-body') || {}).textContent || '',
      badges: li.querySelectorAll('.badge').map((b) => b.textContent),
    })) : [];
    const states = dlg ? dlg.querySelectorAll('.ann-modal-state').map((p) => p.textContent) : [];
    const metaEl = dlg ? dlg.querySelector('.ann-modal-meta') : null;
    const titleEl = dlg ? dlg.querySelector('#dashboard-ann-title') : null;
    return {
      hasDialog: Boolean(dlg),
      dialogOpen: Boolean(dlg && dlg.open),
      dialogTitle: titleEl ? titleEl.textContent : '',
      dialogMeta: metaEl ? metaEl.textContent : '',
      items,
      states,
      fetchCalls,
      replaceCalls,
      storage: Object.assign({}, storage),
      dotHidden: dot ? dot.hidden : null,
      popHidden: pop ? pop.hidden : null,
      popTitle: popTitle ? popTitle.textContent : '',
      popSub: popSub ? popSub.textContent : '',
      btnUnread: btn ? btn.getAttribute('data-unread') : null,
      btnTotal: btn ? btn.getAttribute('data-total') : null,
      btnSeq: btn ? btn.getAttribute('data-latest-seq') : null,
      btnAria: btn ? btn.getAttribute('aria-label') : null,
      btnIsUnread: btn ? btn.classList.contains('is-unread') : null,
      btnFocused,
      winListenerKeys: Object.keys(winListeners),
      innerHtmlAssignments,
    };
  })();
}

(async () => {
  const xss = '<script>alert("xss")<\/script><img src=x onerror=alert(1)>';
  const sampleFeed = {
    total: 2,
    unread_count: 1,
    latest_seq: 9,
    items: [
      {
        announcement_id: 10,
        publish_seq: 8,
        title: xss,
        content: '正文含 XSS：' + xss,
        is_pinned: true,
        is_unread: true,
        send_count: 3,
        is_resent: true,
        edited_after_send: true,
        sender_name: '王主任',
        published_at_utc8: '2026-12-01 10:00',
        updated_at_utc8: '2026-12-01 10:15',
      },
      {
        announcement_id: 11,
        publish_seq: 7,
        title: '寒假开馆时间安排',
        content: '每日 08:30–17:30 开放。',
        is_pinned: false,
        is_unread: false,
        send_count: 1,
        is_resent: false,
        edited_after_send: false,
        author_display_name: '赵老师',
        published_at_utc8: '2026-12-02 08:30',
      },
    ],
  };

  const _now = new Date();
  const todayStr = String(_now.getFullYear()) + '-' + (_now.getMonth() + 1 < 10 ? '0' : '') + String(_now.getMonth() + 1) + '-' + (_now.getDate() < 10 ? '0' : '') + String(_now.getDate());
  const seenTodayStorage = () => ({ 'library_dashboard_ann_daily_shown_v1:lib_zhang': todayStr });

  // 1) Absent button: complete no-op
  const absent = await runScenario({ noButton: true });

  // 2) Click open (already seen today, has 1 unread -> popover visible initially, click hides popover & marks read)
  let openState = null;
  let initialPopState = null;
  const clickFlow = await runScenario({
    unread: 1,
    total: 2,
    latestSeq: 9,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: sampleFeed },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 9, unread_count: 0, latest_seq: 9, total: 2 } },
    ],
    run: async ({ btn, pop, popTitle, popSub, body, flush }) => {
      initialPopState = { hidden: pop.hidden, title: popTitle.textContent, sub: popSub.textContent };
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      openState = { open: dlg.open, popHidden: pop.hidden };
      // Backdrop click closes dialog and restores focus to trigger button
      dlg.dispatch('click', { target: dlg });
    },
  });

  // 2b) Daily first visit auto-opens once per day (when total > 0) even without login cookie
  const dailyFirstVisit = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: { 'library_dashboard_ann_daily_shown_v1:lib_zhang': '2026-01-01' },
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0 }) },
    ],
  });
  const dailySecondVisit = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: seenTodayStorage(),
  });
  const dailyZeroAnnouncements = await runScenario({
    unread: 0,
    total: 0,
    latestSeq: 0,
    autoOpen: false,
    storage: {},
  });

  // 3) Auto-open on login (data-auto-open="1") + URL cleanup + hash focus
  const loginAuto = await runScenario({
    unread: 1,
    total: 2,
    latestSeq: 9,
    autoOpen: true,
    storage: seenTodayStorage(),
    url: 'https://dashboard.example/dashboard/librarian?view=cases&announcements=open#announcement-11',
    fetchHandlers: [
      { ok: true, status: 200, json: sampleFeed },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 9, unread_count: 0, latest_seq: 9, total: 2 } },
    ],
  });

  // 4) Query param ?announcements=open triggers open even when data-auto-open="0"
  const queryAuto = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: seenTodayStorage(),
    url: 'https://dashboard.example/dashboard/librarian?announcements=open',
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0 }) },
    ],
  });

  // 5) Custom events: dashboard:announcement-state shows popover with title, close dismisses popover keeping dot, popover click opens modal focused on latestId
  let afterStateEvt = null;
  let afterPopClose = null;
  const customEvents = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0, latest_seq: 16, total: 10 }) },
    ],
    run: async ({ dot, btn, pop, popOpen, popClose, popTitle, popSub, flush }) => {
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 4, totalCount: 10, latestSeq: 15, hasNew: true, latestTitle: '紧急闭馆通知', latestId: 10 },
      });
      afterStateEvt = {
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        popTitle: popTitle.textContent,
        popSub: popSub.textContent,
        aria: btn.getAttribute('aria-label'),
        unread: btn.getAttribute('data-unread'),
        total: btn.getAttribute('data-total'),
        seq: btn.getAttribute('data-latest-seq'),
        isUnread: btn.classList.contains('is-unread'),
      };
      popClose.click();
      afterPopClose = { popHidden: pop.hidden, dotHidden: dot.hidden };
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 1, totalCount: 10, latestSeq: 16, hasNew: true, latestTitle: '系统恢复通知', latestId: 10 },
      });
      popOpen.click();
      await flush();
    },
  });

  // 6) Cross-tab storage sync: lower seq keeps dot & popover, >= latestSeq clears both
  let afterLowerSeq = null;
  const storageSync = await runScenario({
    unread: 2,
    total: 5,
    latestSeq: 7,
    storage: seenTodayStorage(),
    run: async ({ dot, pop, btn, storage }) => {
      storage['library_dashboard_ann_read_seq_v1:lib_zhang'] = '5';
      global.window.dispatchEvent({ type: 'storage', key: 'library_dashboard_ann_read_seq_v1:lib_zhang', newValue: '5' });
      afterLowerSeq = { dotHidden: dot.hidden, popHidden: pop.hidden, unread: btn.getAttribute('data-unread') };
      storage['library_dashboard_ann_read_seq_v1:lib_zhang'] = '7';
      global.window.dispatchEvent({ type: 'storage', key: 'library_dashboard_ann_read_seq_v1:lib_zhang', newValue: '7' });
    },
  });

  // 7) Error state + retry -> empty state
  let errSnapshot = null;
  const errorAndEmpty = await runScenario({
    storage: seenTodayStorage(),
    unread: 0,
    total: 0,
    latestSeq: 0,
    fetchHandlers: [
      { reject: 'network down' },
      { ok: true, status: 200, json: { items: [], total: 0, unread_count: 0, latest_seq: 0 } },
    ],
    run: async ({ btn, body, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const errStates = dlg.querySelectorAll('.ann-modal-state').map((p) => p.textContent);
      const retryBtn = dlg.querySelector('.ann-modal-error') && dlg.querySelector('.ann-modal-error').querySelector('button');
      errSnapshot = { errStates, retryText: retryBtn ? retryBtn.textContent : '' };
      retryBtn.click();
      await flush();
    },
  });

  const pinnedPage = [];
  for (let seq = 100; seq >= 1; seq--) {
    pinnedPage.push({
      announcement_id: seq,
      publish_seq: seq,
      title: '置顶公告 ' + seq,
      content: '分页正文',
      is_pinned: true,
      is_unread: true,
    });
  }
  let paginationState = null;
  const paginated = await runScenario({
    unread: 102,
    total: 102,
    latestSeq: 102,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: { total: 102, unread_count: 102, latest_seq: 102, snapshot_seq: 101, next_cursor: '0:101:next:0:0:1:1', items: pinnedPage } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 100, unread_count: 2, latest_seq: 102, total: 102 } },
      { ok: true, status: 200, json: { total: 102, unread_count: 2, latest_seq: 102, snapshot_seq: 101, previous_cursor: '0:101:prev:0:0:1:1', items: [{ announcement_id: 101, publish_seq: 101, title: '较旧普通公告', content: '正文', is_pinned: false, is_unread: true }] } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 101, unread_count: 1, latest_seq: 102, total: 102 } },
      { ok: true, status: 200, json: { total: 102, unread_count: 1, latest_seq: 102, snapshot_seq: 102, next_cursor: '0:102:next:0:0:1:1', items: pinnedPage.map((item) => Object.assign({}, item, { is_unread: false })) } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 101, unread_count: 1, latest_seq: 102, total: 102 } },
    ],
    run: async ({ btn, body, fetchCalls, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const nav = dlg.querySelector('.ann-modal-pagination');
      nav.children[1].click();
      await flush();
      paginationState = {
        olderUrl: fetchCalls[2].url,
        pageIds: dlg.querySelectorAll('.ann-modal-item').map((item) => item.getAttribute('data-ann-id')),
        refreshVisible: !nav.children[0].hidden,
        refreshLabel: nav.children[0].textContent,
      };
      nav.children[0].click();
      await flush();
    },
  });

  console.log(JSON.stringify({
    todayStr,
    absent,
    initialPopState,
    clickFlow,
    openState,
    dailyFirstVisit,
    dailySecondVisit,
    dailyZeroAnnouncements,
    loginAuto,
    queryAuto,
    customEvents,
    afterStateEvt,
    afterPopClose,
    storageSync,
    afterLowerSeq,
    errorAndEmpty,
    errSnapshot,
    paginationState,
    paginated,
  }));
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

        # 1) Absent button does nothing
        absent = out["absent"]
        self.assertFalse(absent["hasDialog"])
        self.assertEqual(absent["fetchCalls"], [])
        self.assertEqual(absent["winListenerKeys"], [])
        self.assertEqual(absent["innerHtmlAssignments"], 0)

        # 2) Click open, XSS-safe render, mark read, localStorage sync, backdrop close
        self.assertFalse(out["initialPopState"]["hidden"])
        self.assertEqual(out["initialPopState"]["title"], "有新的公告")
        self.assertEqual(out["initialPopState"]["sub"], "点击查看最新公告")
        cf = out["clickFlow"]
        self.assertTrue(out["openState"]["open"])
        self.assertTrue(out["openState"]["popHidden"])

        # 2b) Daily first visit auto-opens once per calendar day (when total > 0)
        dfv = out["dailyFirstVisit"]
        self.assertTrue(dfv["dialogOpen"])
        self.assertTrue(dfv["popHidden"])
        self.assertEqual(
            dfv["storage"]["library_dashboard_ann_daily_shown_v1:lib_zhang"],
            out["todayStr"],
        )
        dsv = out["dailySecondVisit"]
        self.assertFalse(dsv["dialogOpen"])
        self.assertEqual(dsv["fetchCalls"], [])
        dza = out["dailyZeroAnnouncements"]
        self.assertFalse(dza["dialogOpen"])
        self.assertEqual(dza["fetchCalls"], [])
        self.assertTrue(cf["hasDialog"])
        self.assertFalse(cf["dialogOpen"])  # closed by backdrop click
        self.assertEqual(cf["btnFocused"], 1)  # focus restored to trigger button
        self.assertEqual(cf["dialogTitle"], "公告通知")
        self.assertEqual(cf["dialogMeta"], "1 条未读 · 共 2 条 · 按日期排序")
        self.assertEqual(cf["innerHtmlAssignments"], 0)

        self.assertEqual(len(cf["items"]), 2)
        pinned_it, plain_it = cf["items"]
        self.assertEqual(pinned_it["id"], "10")
        self.assertIn("ann-modal-item--pinned", pinned_it["cls"])
        self.assertIn("ann-modal-item--unread", pinned_it["cls"])
        self.assertTrue(pinned_it["open"])
        self.assertNotIn("ann-modal-item--read", pinned_it["cls"])
        self.assertEqual(pinned_it["badges"], ["置顶", "未读"])
        self.assertIn('<script>alert("xss")</script>', pinned_it["title"])
        self.assertIn("正文含 XSS：<script>", pinned_it["body"])
        self.assertEqual(pinned_it["meta"], "王主任 · 2026-12-01 10:00")
        self.assertNotIn("已修订重发", pinned_it["meta"])
        self.assertNotIn("重发于", pinned_it["meta"])

        self.assertEqual(plain_it["id"], "11")
        self.assertNotIn("ann-modal-item--pinned", plain_it["cls"])
        self.assertNotIn("ann-modal-item--unread", plain_it["cls"])
        self.assertFalse(plain_it["open"])
        self.assertIn("ann-modal-item--read", plain_it["cls"])
        self.assertEqual(plain_it["badges"], [])
        self.assertEqual(plain_it["meta"], "赵老师 · 2026-12-02 08:30")

        # Feed GET + read POST verified
        self.assertEqual(len(cf["fetchCalls"]), 2)
        self.assertEqual(cf["fetchCalls"][0]["url"], "/dashboard/announcements/feed")
        self.assertEqual(cf["fetchCalls"][0]["method"], "GET")
        self.assertEqual(cf["fetchCalls"][1]["url"], "/dashboard/announcements/read")
        self.assertEqual(cf["fetchCalls"][1]["method"], "POST")
        self.assertEqual(cf["fetchCalls"][1]["opts"]["body"], "publish_seqs=8%2C7")
        self.assertEqual(
            cf["fetchCalls"][1]["opts"]["headers"]["Content-Type"],
            "application/x-www-form-urlencoded;charset=UTF-8",
        )
        # Dot cleared & localStorage written
        self.assertTrue(cf["dotHidden"])
        self.assertEqual(cf["btnUnread"], "0")
        self.assertFalse(cf["btnIsUnread"])
        self.assertEqual(cf["btnAria"], "查看公告")
        self.assertEqual(cf["storage"]["library_dashboard_ann_read_seq_v1:lib_zhang"], "9")

        # 3) Login auto-open + URL replaceState + hash focus
        la = out["loginAuto"]
        self.assertTrue(la["dialogOpen"])
        self.assertEqual(la["replaceCalls"], ["/dashboard/librarian?view=cases#announcement-11"])
        self.assertFalse(la["items"][0]["focused"])
        self.assertTrue(la["items"][1]["focused"])
        self.assertEqual(la["items"][1]["scrolled"], {"block": "nearest"})

        # 4) ?announcements=open triggers open and cleans URL
        qa = out["queryAuto"]
        self.assertTrue(qa["dialogOpen"])
        self.assertEqual(qa["replaceCalls"], ["/dashboard/librarian"])
        self.assertEqual(len(qa["fetchCalls"]), 1)  # unread_count=0 -> no POST /read

        # 5) Custom events + popover reminder box
        ase = out["afterStateEvt"]
        self.assertFalse(ase["dotHidden"])
        self.assertFalse(ase["popHidden"])
        self.assertEqual(ase["popTitle"], "有 4 条新公告")
        self.assertEqual(ase["popSub"], "紧急闭馆通知")
        self.assertTrue(ase["isUnread"])
        self.assertEqual(ase["unread"], "4")
        self.assertEqual(ase["total"], "10")
        self.assertEqual(ase["seq"], "15")
        self.assertEqual(ase["aria"], "查看公告（4 条未读）")
        self.assertTrue(out["afterPopClose"]["popHidden"])
        self.assertFalse(out["afterPopClose"]["dotHidden"])
        ce = out["customEvents"]
        self.assertTrue(ce["dialogOpen"])
        self.assertTrue(ce["popHidden"])
        self.assertTrue(ce["items"][0]["focused"])
        self.assertEqual(ce["items"][0]["scrolled"], {"block": "nearest"})

        # 6) Cross-tab storage sync
        self.assertFalse(out["afterLowerSeq"]["dotHidden"])
        self.assertFalse(out["afterLowerSeq"]["popHidden"])
        self.assertEqual(out["afterLowerSeq"]["unread"], "2")
        ss = out["storageSync"]
        self.assertTrue(ss["dotHidden"])
        self.assertTrue(ss["popHidden"])
        self.assertEqual(ss["btnUnread"], "0")
        self.assertFalse(ss["btnIsUnread"])
        self.assertEqual(ss["btnAria"], "查看公告")

        # 7) Fetch error + retry -> empty state
        self.assertEqual(out["errSnapshot"]["errStates"], ["公告加载失败，请稍后重试。"])
        self.assertEqual(out["errSnapshot"]["retryText"], "重新加载")
        ee = out["errorAndEmpty"]
        self.assertEqual(ee["states"], ["管理员暂未发布公告。"])
        self.assertEqual(ee["dialogMeta"], "共 0 条 · 按日期排序")
        self.assertEqual(len(ee["fetchCalls"]), 2)
        pagination = out["paginated"]
        self.assertEqual([item["id"] for item in pagination["items"]], [str(seq) for seq in range(100, 0, -1)])
        self.assertIn("/dashboard/announcements/feed?cursor=", out["paginationState"]["olderUrl"])
        self.assertEqual(out["paginationState"]["pageIds"], ["101"])
        self.assertTrue(out["paginationState"]["refreshVisible"])
        self.assertEqual(out["paginationState"]["refreshLabel"], "查看新公告")
        self.assertEqual(len(pagination["fetchCalls"]), 5)

if __name__ == "__main__":
    unittest.main()
