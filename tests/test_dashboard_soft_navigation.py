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

class DashboardRouteTestsSoftNavigation(_DashboardRouteTestsSupport):
    def test_unified_soft_nav_csp_rag_tabs_and_swap_behavior(self) -> None:
        headers = self._request_headers("admin", "admin-test-password")
        expected_sha = f"'sha256-{dashboard_module._SOFT_NAV_SCRIPT_SHA256}'"
        for path in (
            "/dashboard/librarian",
            "/dashboard/admin",
            "/dashboard/presets",
            "/dashboard/admin/logs",
            "/dashboard/eval",
            "/dashboard/admin/rag",
            "/dashboard/admin/monitor",
        ):
            with self.subTest(path=path):
                res = self.client.request("GET", path, headers=headers)
                self.assertEqual(res.status_code, 200)
                self.assertIn(expected_sha, res.headers.get("content-security-policy", ""))
                self.assertIn("dashboard:content-swapped", res.text)
                if path == "/dashboard/admin/rag":
                    self.assertIn('class="view-tabs rag-tabs"', res.text)
                    self.assertIn("view-tab-count", res.text)
                if path == "/dashboard/librarian":
                    self.assertIn('<h1 id="page-title" tabindex="-1">待办咨询</h1>', res.text)
                    self.assertIn(".panel--queue-main .case-filter-toggle a[href]", res.text)

        css_res = self.client.request("GET", "/dashboard/static/dashboard.css", headers=headers)
        self.assertEqual(css_res.status_code, 200)
        self.assertIn(".view-swap-loading", css_res.text)
        self.assertIn(".view-swap-enter", css_res.text)

        import json
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            return

        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');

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
  };
}

function mkNode(tag, opts) {
  const o = opts || {};
  const attrs = Object.assign({}, o.attrs || {});
  const node = {
    nodeType: 1,
    tagName: String(tag || 'DIV').toUpperCase(),
    id: o.id || '',
    classList: mkClassList(o.classes),
    children: [],
    parentNode: null,
    innerHTML: o.innerHTML || '',
    href: o.href || '',
    target: '',
    value: o.value || '',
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
      return c;
    },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    matches(sel) {
      if (sel.indexOf('.dashboard-grid') >= 0 && this.classList.contains('dashboard-grid')) return true;
      if (sel.indexOf('form.logs-filter-form') >= 0 && this.classList.contains('logs-filter-form')) return true;
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (sel.indexOf('.view-tabs a[href]') >= 0 && cur.tagName === 'A' && cur.href && cur.parentNode && cur.parentNode.classList.contains('view-tabs')) return cur;
        if (sel === '.view-tabs,.rag-tabs' && cur.classList.contains('view-tabs')) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(sel) {
      if (sel === '.page-meta') return this.children.find((c) => c.classList.contains('page-meta')) || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'a[href]') return this.children.filter((c) => c.tagName === 'A' && c.href);
      return [];
    },
  };
  return node;
}

const main = mkNode('main', { id: 'main-content' });
const head = mkNode('section', { classes: ['page-head'] });
const headMeta = mkNode('div', { classes: ['page-meta'], innerHTML: 'snap-1' });
head.appendChild(headMeta);
const nav = mkNode('nav', { classes: ['view-tabs'] });
const tabRuns = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=runs', attrs: { 'aria-current': 'page' } });
const tabCases = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=cases' });
nav.appendChild(tabRuns);
nav.appendChild(tabCases);
const grid = mkNode('div', { classes: ['dashboard-grid'], innerHTML: 'runs-body' });
main.appendChild(head);
main.appendChild(nav);
main.appendChild(grid);

const docListeners = {};
const winListeners = {};
const swappedEvents = [];
const pushedUrls = [];
const fetched = [];

global.location = {
  href: 'https://example.test/dashboard/eval?tab=runs',
  origin: 'https://example.test',
  pathname: '/dashboard/eval',
  search: '?tab=runs',
  hash: '',
  assign(u) { pushedUrls.push('ASSIGN:' + u); },
};
global.history = {
  pushState(_s, _t, u) {
    pushedUrls.push(u);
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
  this.signal = {};
  this.abort = () => {};
};
global.DOMParser = function DOMParser() {
  this.parseFromString = (html) => {
    const nextMain = mkNode('main', { id: 'main-content' });
    const nextHead = mkNode('section', { classes: ['page-head'] });
    nextHead.appendChild(mkNode('div', { classes: ['page-meta'], innerHTML: html.indexOf('cases') >= 0 ? 'snap-2' : 'snap-1' }));
    const nextNav = mkNode('nav', { classes: ['view-tabs'] });
    const nextGrid = mkNode('div', { classes: ['dashboard-grid'], innerHTML: html });
    nextMain.appendChild(nextHead);
    nextMain.appendChild(nextNav);
    nextMain.appendChild(nextGrid);
    return {
      title: html.indexOf('cases') >= 0 ? '评测工作台 · 题库' : '评测工作台',
      getElementById(id) { return id === 'main-content' ? nextMain : null; },
    };
  };
};
global.fetch = (url, opts) => {
  fetched.push({ url, xrw: opts && opts.headers && opts.headers['X-Requested-With'] });
  return Promise.resolve({
    ok: true,
    status: 200,
    url: 'https://example.test' + url,
    text: () => Promise.resolve('BODY:' + url),
  });
};
global.window = {
  fetch: global.fetch,
  DOMParser: global.DOMParser,
  AbortController: global.AbortController,
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) {
    if (ev && ev.type === 'dashboard:content-swapped') swappedEvents.push(ev.detail.url);
    (winListeners[ev.type] || []).forEach((fn) => fn(ev));
  },
};
global.document = {
  title: '评测工作台',
  getElementById(id) { return id === 'main-content' ? main : null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

eval(src);

(async () => {
  // 1) Click tabCases -> soft swap, optimistic aria-current, page-head preserved
  let prevented = false;
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false,
    button: 0,
    target: tabCases,
    preventDefault() { prevented = true; },
  }));
  const optimisticCurrent = tabCases.getAttribute('aria-current');
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const headPreserved = main.firstElementChild === head;
  const metaUpdated = headMeta.innerHTML;

  // 2) Navigate back to runs, then click cases again -> served from cache without 3rd fetch
  const runsLink = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=runs' });
  const nav2 = mkNode('nav', { classes: ['view-tabs'] });
  nav2.appendChild(runsLink);
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false, button: 0, target: runsLink, preventDefault() {},
  }));
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const casesLink2 = mkNode('a', { href: 'https://example.test/dashboard/eval?tab=cases' });
  nav2.appendChild(casesLink2);
  docListeners.click.forEach((fn) => fn({
    defaultPrevented: false, button: 0, target: casesLink2, preventDefault() {},
  }));
  for (let i = 0; i < 8; i++) await Promise.resolve();

  console.log(JSON.stringify({
    prevented,
    optimisticCurrent,
    headPreserved,
    metaUpdated,
    fetched,
    pushedUrls,
    swappedEvents,
    title: global.document.title,
  }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._SOFT_NAV_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)
        self.assertTrue(out["prevented"])
        self.assertEqual(out["optimisticCurrent"], "page")
        self.assertTrue(out["headPreserved"])
        self.assertEqual(out["metaUpdated"], "snap-2")
        self.assertEqual(len(out["fetched"]), 2)
        self.assertEqual(out["fetched"][0]["url"], "/dashboard/eval?tab=cases")
        self.assertEqual(out["fetched"][0]["xrw"], "fetch")
        self.assertEqual(len(out["swappedEvents"]), 3)
        self.assertEqual(out["swappedEvents"][2], "/dashboard/eval?tab=cases")
        self.assertEqual(out["title"], "评测工作台 · 题库")

        feedback_harness = (
            harness.replace("/dashboard/eval", "/dashboard/staff-feedback")
            .replace("?tab=runs", "?status=resolved")
            .replace("?tab=cases", "?status=resolved&page=2")
        )
        feedback = json.loads(subprocess.run(
            [node_bin, "-e", feedback_harness],
            input=dashboard_module._SOFT_NAV_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout)
        page_one = "/dashboard/staff-feedback?status=resolved"
        page_two = f"{page_one}&page=2"
        self.assertEqual([r["url"] for r in feedback["fetched"]], [page_two, page_one, page_two])
        self.assertEqual(feedback["swappedEvents"], [page_two, page_one, page_two])

if __name__ == "__main__":
    unittest.main()
