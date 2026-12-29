from __future__ import annotations

import json
import unittest
from support_backend import dashboard as dashboard_module

if __package__:
    from tests._dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsSoftNavigationRebind(_DashboardRouteTestsSupport):
    def test_librarian_script_rebinds_after_soft_nav_from_filtered_views(self) -> None:
        import json
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")

        harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
const softNavSrc = payload.softNav;
const libSrc = payload.librarian;

function runScenario(startView, preserveFocus) {
  function mkClassList(initial) {
    const set = new Set(initial || []);
    return {
      add(...xs) { xs.forEach((x) => set.add(x)); },
      remove(...xs) { xs.forEach((x) => set.delete(x)); },
      toggle(x, force) {
        const on = force === undefined ? !set.has(x) : !!force;
        if (on) set.add(x); else set.delete(x);
        return on;
      },
      contains(x) { return set.has(x); },
      toArray() { return Array.from(set); },
    };
  }

  function matchesOne(el, rawSel) {
    const s = rawSel.trim();
    if (!s || !el || el.nodeType !== 1) return false;
    if (s.includes(' ')) {
      const parts = s.split(/\s+/);
      if (!matchesOne(el, parts[parts.length - 1])) return false;
      let cur = el.parentNode;
      let idx = parts.length - 2;
      while (cur && idx >= 0) {
        if (matchesOne(cur, parts[idx])) idx -= 1;
        cur = cur.parentNode;
      }
      return idx < 0;
    }
    const attrRe = /\[([^\]=^$*]+)(?:([*^$]?=)"?([^"\]]*)"?)?\]/g;
    let m;
    while ((m = attrRe.exec(s)) !== null) {
      const k = m[1];
      const op = m[2];
      const expected = m[3];
      const val = el.getAttribute(k);
      if (op === undefined) {
        if (!el.hasAttribute(k) && !(k === 'href' && el.href)) return false;
      } else if (op === '=') {
        if (val !== expected) return false;
      } else if (op === '*=') {
        if (!String(val || el.href || '').includes(expected)) return false;
      } else if (op === '^=') {
        if (!String(val || el.id || '').startsWith(expected)) return false;
      }
    }
    const base = s.replace(/\[[^\]]*\]/g, '');
    const idMatch = base.match(/#([a-zA-Z0-9_-]+)/);
    if (idMatch && el.id !== idMatch[1]) return false;
    const classes = [];
    const clsRe = /\.([a-zA-Z0-9_-]+)/g;
    while ((m = clsRe.exec(base)) !== null) classes.push(m[1]);
    for (const c of classes) {
      if (!el.classList.contains(c)) return false;
    }
    const tagMatch = base.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
    return true;
  }

  function matchesSel(el, sel) {
    return String(sel || '').split(',').some((part) => matchesOne(el, part));
  }

  function mkNode(tag, opts) {
    const o = opts || {};
    const attrs = Object.assign({}, o.attrs || {});
    const listeners = {};
    const cl = mkClassList(o.classes || (o.className ? String(o.className).split(/\s+/).filter(Boolean) : []));
    const node = {
      nodeType: 1,
      tagName: String(tag || 'DIV').toUpperCase(),
      id: o.id || '',
      classList: cl,
      get className() { return cl.toArray().join(' '); },
      set className(v) {
        cl.toArray().forEach((x) => cl.remove(x));
        String(v || '').split(/\s+/).filter(Boolean).forEach((x) => cl.add(x));
      },
      children: [],
      parentNode: null,
      innerHTML: o.innerHTML || '',
      textContent: o.textContent || '',
      href: o.href || attrs.href || '',
      target: '',
      value: o.value || '',
      hidden: !!o.hidden,
      open: !!o.open,
      focused: false,
      offsetWidth: 1,
      get firstChild() { return this.children[0] || null; },
      get firstElementChild() { return this.children[0] || null; },
      get nextSibling() {
        if (!this.parentNode) return null;
        const idx = this.parentNode.children.indexOf(this);
        return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
      },
      appendChild(c) {
        if (c.parentNode) c.parentNode.removeChild(c);
        c.parentNode = this;
        this.children.push(c);
        return c;
      },
      removeChild(c) {
        const idx = this.children.indexOf(c);
        if (idx >= 0) this.children.splice(idx, 1);
        c.parentNode = null;
        if (c.contains(document.activeElement)) document.activeElement = document.body;
        return c;
      },
      getAttribute(k) {
        if (k === 'href' && this.href && !(k in attrs)) return this.href;
        if (k === 'id' && this.id && !(k in attrs)) return this.id;
        return k in attrs ? attrs[k] : null;
      },
      setAttribute(k, v) {
        attrs[k] = String(v);
        if (k === 'href') this.href = String(v);
        if (k === 'id') this.id = String(v);
      },
      removeAttribute(k) { delete attrs[k]; },
      hasAttribute(k) { return k in attrs || (k === 'href' && !!this.href); },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      _fire(ev, e) { (listeners[ev] || []).forEach((fn) => fn(e)); },
      contains(target) {
        if (target === this) return true;
        return this.children.some((c) => c.contains(target));
      },
      matches(sel) { return matchesSel(this, sel); },
      closest(sel) {
        let cur = this;
        while (cur) {
          if (matchesSel(cur, sel)) return cur;
          cur = cur.parentNode;
        }
        return null;
      },
      querySelector(sel) {
        for (const c of this.children) {
          if (matchesSel(c, sel)) return c;
          const hit = c.querySelector(sel);
          if (hit) return hit;
        }
        return null;
      },
      querySelectorAll(sel) {
        const out = [];
        (function walk(n) {
          for (const c of n.children) {
            if (matchesSel(c, sel)) out.push(c);
            walk(c);
          }
        })(this);
        return out;
      },
      focus() {
        this.focused = true;
        document.activeElement = this;
        (docListeners.focusin || []).forEach((fn) => fn({ type: 'focusin', target: this }));
      },
      showModal() { this.open = true; },
      close() { this.open = false; this._fire('close', {}); },
      scrollIntoView() {},
    };
    if (o.href) attrs.href = o.href;
    return node;
  }

  function buildWorkbenchMain(view, marker) {
    const main = mkNode('main', { id: 'main-content' });
    const head = mkNode('section', { classes: ['page-head'] });
    head.appendChild(mkNode('h1', { id: 'page-title', attrs: { tabindex: '-1' } }));
    head.appendChild(mkNode('div', { classes: ['page-meta'], innerHTML: 'meta-' + view }));
    main.appendChild(head);

    const ubWrap = mkNode('div', { id: 'urgent-banners', hidden: !(view === 'all' || view === 'cases') });
    main.appendChild(ubWrap);

    const bar = mkNode('div', { classes: ['workbench-bar'] });
    const nav = mkNode('nav', { classes: ['view-tabs'] });
    const aAll = mkNode('a', { href: 'https://example.test/dashboard/librarian', attrs: view === 'all' ? { 'aria-current': 'page' } : {} });
    const aCases = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=cases', attrs: view === 'cases' ? { 'aria-current': 'page' } : {} });
    aCases.appendChild(mkNode('span', { classes: ['view-tab-count'], textContent: '1' }));
    const aInbox = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=inbox', attrs: view === 'inbox' ? { 'aria-current': 'page' } : {} });
    aInbox.appendChild(mkNode('span', { classes: ['view-tab-count'], textContent: '2' }));
    const aFb = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=feedback', attrs: view === 'feedback' ? { 'aria-current': 'page' } : {} });
    nav.appendChild(aAll);
    nav.appendChild(aCases);
    nav.appendChild(aInbox);
    nav.appendChild(aFb);
    bar.appendChild(nav);

    const psCtrl = mkNode('div', { classes: ['page-size-control'] });
    const psPresets = mkNode('div', { classes: ['page-size-presets'] });
    const ps20 = mkNode('a', { href: 'https://example.test/dashboard/librarian?view=' + view + '&page_size=20', attrs: { 'data-page-size': '20' } });
    psPresets.appendChild(ps20);
    psCtrl.appendChild(psPresets);
    const psInput = mkNode('input', { classes: ['page-size-input'], value: '50' });
    psCtrl.appendChild(psInput);
    bar.appendChild(psCtrl);
    main.appendChild(bar);

    const grid = mkNode('div', { classes: view === 'all' ? ['dashboard-grid', 'dashboard-grid--workbench'] : ['dashboard-grid'] });
    if (view === 'all' || view === 'cases') {
      const q = mkNode('section', { classes: ['panel', 'panel--queue-main'] });
      const togWrap = mkNode('div', { classes: ['case-filter-toggle'] });
      togWrap.appendChild(mkNode('a', { href: 'https://example.test/dashboard/librarian?view=' + view + '&show=all', textContent: '显示全部' }));
      q.appendChild(togWrap);
      q.appendChild(mkNode('div', { classes: ['queue-marker'], textContent: marker || ('q-' + view) }));
      grid.appendChild(q);
    }
    if (view === 'all' || view === 'inbox') {
      const ib = mkNode('div', { id: 'inbox', innerHTML: '<section data-inbox-count="2" data-inbox-total="2">init</section>' });
      const sec = mkNode('section', { attrs: { 'data-inbox-count': '2', 'data-inbox-total': '2' } });
      const li = mkNode('li', { classes: ['case-row', 'case-row--compact'], attrs: { 'data-inbox-seq': '42' } });
      const histBtn = mkNode('button', { attrs: { 'data-inbox-history-seq': '42' }, textContent: '查看历史' });
      const autoCard = mkNode('div', { classes: ['inbox-auto-reply'] });
      autoCard.appendChild(mkNode('div', { classes: ['inbox-auto-reply-body'], textContent: '影子回复草稿内容' }));
      autoCard.appendChild(mkNode('button', { attrs: { 'data-fill-shadow': '1' }, textContent: '填入回复框' }));
      li.appendChild(histBtn);
      li.appendChild(autoCard);
      sec.appendChild(li);
      ib.appendChild(sec);
      grid.appendChild(ib);
    }
    if (view === 'all' || view === 'feedback') {
      grid.appendChild(mkNode('section', { id: 'feedback' }));
    }
    if (view === 'all' || view === 'cases') {
      grid.appendChild(mkNode('section', { classes: ['panel--recent-closed'] }));
    }
    main.appendChild(grid);
    return main;
  }

  const body = mkNode('body');
  const rootMain = buildWorkbenchMain(startView, 'initial-' + startView);
  body.appendChild(rootMain);

  const docListeners = {};
  const winListeners = {};
  const fetched = [];
  const swappedUrls = [];
  let abortedCount = 0;

  function dispatchBubbleClick(target, detail = 1) {
    const ev = {
      type: 'click',
      target,
      button: 0,
      detail,
      metaKey: false,
      ctrlKey: false,
      shiftKey: false,
      altKey: false,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this._stopped = true; },
    };
    let cur = target;
    while (cur && !ev._stopped) {
      cur._fire('click', ev);
      cur = cur.parentNode;
    }
    if (!ev._stopped) {
      (docListeners.click || []).forEach((fn) => fn(ev));
    }
    return ev;
  }

  const startUrl = startView === 'all'
    ? 'https://example.test/dashboard/librarian'
    : 'https://example.test/dashboard/librarian?view=' + startView;
  global.location = {
    href: startUrl,
    origin: 'https://example.test',
    pathname: '/dashboard/librarian',
    search: startView === 'all' ? '' : '?view=' + startView,
    hash: '',
    assign(u) { fetched.push('ASSIGN:' + u); },
  };
  global.history = {
    pushState(_s, _t, u) {
      const parsed = new URL(u, 'https://example.test');
      global.location.href = parsed.href;
      global.location.pathname = parsed.pathname;
      global.location.search = parsed.search;
    },
    replaceState(_s, _t, u) {
      const parsed = new URL(u, 'https://example.test');
      global.location.href = parsed.href;
      global.location.pathname = parsed.pathname;
      global.location.search = parsed.search;
    },
  };
  global.CustomEvent = function CustomEvent(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  };
  global.AbortController = function AbortController() {
    this.signal = { aborted: false };
    this.abort = () => {
      if (!this.signal.aborted) {
        this.signal.aborted = true;
        abortedCount += 1;
      }
    };
  };
  global.DOMParser = function DOMParser() {
    this.parseFromString = (html) => {
      if (html.startsWith('PAGE:')) {
        const v = html.slice(5);
        const nextMain = buildWorkbenchMain(v, 'swapped-' + v);
        return {
          title: '待办咨询 · ' + v,
          getElementById(id) { return id === 'main-content' ? nextMain : null; },
        };
      }
      const fragBody = mkNode('body');
      const child = mkNode('section', {
        classes: html.includes('panel--queue-main') ? ['panel', 'panel--queue-main'] : [],
        attrs: html.includes('data-inbox-count') ? { 'data-inbox-count': '5', 'data-inbox-total': '5' } : {},
      });
      child.appendChild(mkNode('div', { classes: ['live-updated'], textContent: html }));
      fragBody.appendChild(child);
      return { body: fragBody };
    };
  };

  let holdPendingAutoResolve = null;
  let fragSeq = 0;
  global.fetch = (url, opts) => {
    fetched.push(url);
    if (url.startsWith('/dashboard/librarian/inbox/42/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 42,
          topic_kind: 'single',
          topic_label: '新话题',
          is_new_topic: true,
          summary_text: '共 1 条',
          case: null,
          items: [{ role: 'reader', role_label: '读者', content: 'Swapped inbox history ok', time_short: '12-05 21:00', is_current: true }],
          reply: { permitted: true, can_reply: true, remaining_quota: 5, action: '/dashboard/librarian/inbox/42/reply' },
        }),
      });
    }
    if (url.startsWith('/dashboard/librarian/lists-fragment')) {
      fragSeq += 1;
      const myFragSeq = fragSeq;
      const makeResp = () => ({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          open_total: 7,
          urgent_html: '<section class="urgent-banner">urgent-live-' + myFragSeq + '</section>',
          queue_html: '<section class="panel--queue-main">queue-live-' + myFragSeq + ':' + url + '</section>',
          inbox_html: '<section data-inbox-count="5" data-inbox-total="5">inbox-live-' + myFragSeq + ':' + url + '</section>',
        }),
      });
      if (holdPendingAutoResolve === 'ARMED') {
        return new Promise((resolve) => {
          holdPendingAutoResolve = () => resolve(makeResp());
        });
      }
      return Promise.resolve(makeResp());
    }
    const parsed = new URL(url, 'https://example.test');
    const v = parsed.searchParams.get('view') || 'all';
    return Promise.resolve({
      ok: true,
      status: 200,
      url: parsed.href,
      text: () => Promise.resolve('PAGE:' + v),
    });
  };

  global.window = {
    fetch: global.fetch,
    DOMParser: global.DOMParser,
    AbortController: global.AbortController,
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) {
      if (ev && ev.type === 'dashboard:content-swapped') swappedUrls.push(ev.detail.url);
      (winListeners[ev.type] || []).forEach((fn) => fn(ev));
    },
  };
  global.document = {
    title: '待办咨询',
    hidden: false,
    activeElement: null,
    body,
    contains(n) { return body.contains(n); },
    createElement(tag) { return mkNode(tag); },
    getElementById(id) {
      if (id === 'main-content') return rootMain;
      return body.querySelector('#' + id);
    },
    querySelector(sel) { return body.querySelector(sel); },
    querySelectorAll(sel) { return body.querySelectorAll(sel); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  // Load in exact HTML page order: _SOFT_NAV_SCRIPT then _LIBRARIAN_TABS_SCRIPT
  eval(softNavSrc);
  eval(libSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }

  return (async () => {
    if (startView === 'cases') {
      // Arm an in-flight autoRefresh on view=cases before switching tabs
      holdPendingAutoResolve = 'ARMED';
      global.window.dispatchEvent({ type: 'dashboard:new-messages' });
      const resolveStaleAuto = typeof holdPendingAutoResolve === 'function' ? holdPendingAutoResolve : null;
      holdPendingAutoResolve = null;

      // 1) Activate "读者私信" with the keyboard and switch to view=inbox.
      const inboxTab = rootMain.querySelector('.view-tabs a[href*="view=inbox"]');
      inboxTab.focus();
      dispatchBubbleClick(inboxTab, 0);
      const focusDuringNav = preserveFocus ? mkNode('button') : null;
      if (focusDuringNav) { body.appendChild(focusDuringNav); focusDuringNav.focus(); }
      await flush();
      const headingFocused = document.activeElement === rootMain.querySelector('#page-title');
      const asyncFocusPreserved = !!focusDuringNav && document.activeElement === focusDuringNav;

      // Resolve stale pre-swap autoRefresh response; it must NOT clobber new view or leave autoInFlight stuck
      if (resolveStaleAuto) {
        resolveStaleAuto();
        await flush();
      }

      // 2) Click button[data-inbox-history-seq="42"] on newly swapped #inbox
      const histBtn = rootMain.querySelector('#inbox button[data-inbox-history-seq="42"]');
      dispatchBubbleClick(histBtn);
      await flush();
      const histDlg = body.querySelector('#inbox-history-dialog');
      const histBody = histDlg ? histDlg.querySelector('.inbox-history-item-body') : null;
      const historyDlgOpen = !!(histDlg && histDlg.open);
      const historyText = histBody ? histBody.textContent : '';

      // 3) Filling a shadow draft reopens the same conversation after soft navigation.
      histDlg.close();
      const fillBtn = rootMain.querySelector('#inbox button[data-fill-shadow]');
      dispatchBubbleClick(fillBtn);
      await flush();
      const replyTa = histDlg.querySelector('textarea[name="reply_text"]');
      const shadowVal = replyTa.value;
      const shadowOpen = histDlg.open;
      const shadowFocused = replyTa.focused;
      histDlg.close();
      // A dismissed shadow draft must not block later inbox refresh.
      global.window.dispatchEvent({ type: 'dashboard:new-messages' });
      await flush();
      const liveInboxMarker = rootMain.querySelector('#inbox .live-updated');

      // 4) Switch to "全部视图" -> soft-nav swaps all panels, closes open history dialog, then instant tab toggle requires 0 fetches
      const allTab = rootMain.querySelector('.view-tabs a[href]');
      dispatchBubbleClick(allTab);
      await flush();
      const historyDlgClosedOnSwap = !!(histDlg && !histDlg.open);
      const fetchesBeforeInstantToggle = fetched.length;
      const casesTabOnAll = rootMain.querySelector('.view-tabs a[href*="view=cases"]');
      dispatchBubbleClick(casesTabOnAll);
      await flush();
      const instantToggleNoFetch = fetched.length === fetchesBeforeInstantToggle;
      const ibAfterInstant = rootMain.querySelector('#inbox');
      const inboxHiddenAfterInstantToggle = !!(ibAfterInstant && ibAfterInstant.hidden);

      return {
        swappedUrls,
        abortedCount,
        headingFocused,
        asyncFocusPreserved,
        historyFetchTriggered: fetched.some((u) => u === '/dashboard/librarian/inbox/42/history?scope=session'),
        historyDlgOpen,
        historyDlgClosedOnSwap,
        historyText,
        shadowVal,
        shadowOpen,
        shadowFocused,
        liveInboxUpdated: !!(liveInboxMarker && liveInboxMarker.textContent.includes('only=inbox')),
        instantToggleNoFetch,
        inboxHiddenAfterInstantToggle,
      };
    }

    // Symmetrical scenario: start on view=inbox -> click "待办工单" (view=cases)
    const casesTab = rootMain.querySelector('.view-tabs a[href*="view=cases"]');
    dispatchBubbleClick(casesTab);
    await flush();

    // Clicking .case-filter-toggle on swapped view=cases triggers lists-fragment with show=all&only=queue
    const showAllLink = rootMain.querySelector('.panel--queue-main .case-filter-toggle a[href]');
    dispatchBubbleClick(showAllLink);
    await flush();

    // autoRefresh on swapped view=cases updates queue, urgent banners, and open cases tab count
    const autoBefore = fetched.length;
    global.window.dispatchEvent({ type: 'dashboard:new-messages' });
    await flush();
    const autoUrls = fetched.slice(autoBefore);
    const liveQueueMarker = rootMain.querySelector('.panel--queue-main .live-updated');
    const liveUrgentMarker = rootMain.querySelector('#urgent-banners .live-updated');
    const openCountAfterAuto = rootMain.querySelector('.view-tabs a[href*="view=cases"] .view-tab-count').textContent;

    // Clicking page-size=20 on swapped view=cases triggers lists-fragment with page_size=20
    const ps20 = rootMain.querySelector('.page-size-control a[data-page-size="20"]');
    dispatchBubbleClick(ps20);
    await flush();

    return {
      swappedUrls,
      liveQueueUpdated: !!(liveQueueMarker && liveQueueMarker.textContent.includes('only=queue')),
      liveUrgentUpdated: !!(liveUrgentMarker && liveUrgentMarker.textContent.includes('urgent-live')),
      openCountAfterAuto,
      caseFilterFetched: fetched.some((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('show=all') && u.includes('only=queue')),
      pageSizeFetched: fetched.some((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('page_size=20')),
      autoRefreshCount: autoUrls.filter((u) => u.includes('/dashboard/librarian/lists-fragment') && u.includes('only=queue')).length,
    };
  })();
}

(async () => {
  const fromCases = await runScenario('cases');
  const focusPreserved = await runScenario('cases', true);
  const fromInbox = await runScenario('inbox');
  console.log(JSON.stringify({ fromCases, focusPreserved, fromInbox }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps(
                {
                    "softNav": dashboard_module._SOFT_NAV_SCRIPT,
                    "librarian": dashboard_module._LIBRARIAN_TABS_SCRIPT,
                }
            ),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)

        from_cases = out["fromCases"]
        self.assertEqual(
            from_cases["swappedUrls"],
            ["/dashboard/librarian?view=inbox", "/dashboard/librarian"],
        )
        self.assertGreaterEqual(from_cases["abortedCount"], 1)
        self.assertTrue(from_cases["headingFocused"])
        self.assertTrue(out["focusPreserved"]["asyncFocusPreserved"])
        self.assertTrue(from_cases["historyFetchTriggered"])
        self.assertTrue(from_cases["historyDlgOpen"])
        self.assertTrue(from_cases["historyDlgClosedOnSwap"])
        self.assertEqual(from_cases["historyText"], "Swapped inbox history ok")
        self.assertEqual(from_cases["shadowVal"], "影子回复草稿内容")
        self.assertTrue(from_cases["shadowOpen"])
        self.assertTrue(from_cases["shadowFocused"])
        self.assertTrue(from_cases["liveInboxUpdated"])
        self.assertTrue(from_cases["instantToggleNoFetch"])
        self.assertTrue(from_cases["inboxHiddenAfterInstantToggle"])

        from_inbox = out["fromInbox"]
        self.assertEqual(from_inbox["swappedUrls"], ["/dashboard/librarian?view=cases"])
        self.assertTrue(from_inbox["liveQueueUpdated"])
        self.assertTrue(from_inbox["liveUrgentUpdated"])
        self.assertEqual(from_inbox["openCountAfterAuto"], "7")
        self.assertTrue(from_inbox["caseFilterFetched"])
        self.assertTrue(from_inbox["pageSizeFetched"])
        self.assertEqual(from_inbox["autoRefreshCount"], 1)

if __name__ == "__main__":
    unittest.main()
