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

class DashboardRouteTestsAutoRefresh(_DashboardRouteTestsSupport):
    def test_librarian_workbench_auto_refresh_payload_and_js_runtime(self):
        import json
        import shutil
        import subprocess

        # 1) /dashboard/librarian renders #urgent-banners container and lists-fragment returns urgent_html + open_total
        emg = self.store.create_staff_case(
            account_id="gh_test",
            reader_id="u_emg_auto",
            case_kind="emergency",
            summary="漏水紧急处理",
            latest_message="三楼阅览室漏水了！",
        )
        self.assertGreater(emg.case_id, 0)
        self.store.create_dashboard_user(
            username="circulation_librarian",
            password="librarian-test-password",
            display_name="流通馆员",
            role="librarian",
            department="circulation",
        )
        librarian_headers = self._request_headers("circulation_librarian", "librarian-test-password")
        page_res = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=librarian_headers,
        )
        self.assertEqual(page_res.status_code, 200)
        self.assertIn('<div id="urgent-banners">', page_res.text)
        self.assertIn("漏水紧急处理", page_res.text)

        frag_res = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment",
            headers=librarian_headers,
        )
        self.assertEqual(frag_res.status_code, 200)
        payload = json.loads(frag_res.text)
        self.assertIn("urgent_html", payload)
        self.assertIn("漏水紧急处理", payload["urgent_html"])
        self.assertIsInstance(payload.get("open_total"), int)
        self.assertGreaterEqual(payload["open_total"], 1)

        # 2) Node.js runtime verification of _LIBRARIAN_TABS_SCRIPT auto-refresh behavior
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
const timers = [];
let pollIdx = 0;
let queueSwaps = 0;
let inboxSwaps = 0;
let urgentSwaps = 0;
const loc = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.location = loc;
global.history = { replaceState() {} };
function mkEl(attrs) {
  const listeners = {};
  const attrsMap = Object.assign({}, attrs || {});
  const el = {
    hidden: false,
    value: attrsMap.value || '',
    className: '',
    innerHTML: '',
    textContent: '',
    tagName: (attrsMap.tagName || 'DIV').toUpperCase(),
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrsMap ? attrsMap[k] : null; },
    setAttribute(k, v) { attrsMap[k] = String(v); if (k === 'href') el.href = String(v); },
    removeAttribute(k) { delete attrsMap[k]; },
    hasAttribute(k) { return k in attrsMap; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  if (attrsMap.href) el.href = attrsMap.href;
  return el;
}
const casesTabCount = mkEl();
const linkAll = mkEl({ href: '/dashboard/librarian' });
const linkCases = mkEl({ href: '/dashboard/librarian?view=cases' });
const linkInbox = mkEl({ href: '/dashboard/librarian?view=inbox' });
const nav = mkEl();
nav.querySelectorAll = (sel) => (sel === 'a[href]' ? [linkAll, linkCases, linkInbox] : []);
nav.querySelector = (sel) => (sel.indexOf('view=cases') >= 0 ? casesTabCount : null);
const q = mkEl();
let transferOpen = false;
q.querySelector = (sel) => sel === 'details.inbox-action-details[open] form[action$="/transfer"]' && transferOpen ? {} : null;
const origQAppend = q.appendChild.bind(q);
q.appendChild = (c) => { queueSwaps += 1; return origQAppend(c); };
const ib = mkEl();
let inboxModalOpen = false;
ib.querySelector = (sel) => sel === 'dialog.inbox-operation-dialog[open]' && inboxModalOpen ? {} : null;
function disclosures(open) {
  return ['operations-1', 'auto-1'].map(key => {
    const d = mkEl({ 'data-inbox-toggle-key': key });
    d.open = open;
    return d;
  });
}
let inboxDisclosures = disclosures(true);
ib.querySelectorAll = (sel) => {
  if (sel === 'details[data-inbox-toggle-key][open]') return inboxDisclosures.filter(d => d.open);
  if (sel === 'details[data-inbox-toggle-key]') return inboxDisclosures;
  return [];
};
const origIbAppend = ib.appendChild.bind(ib);
ib.appendChild = (c) => { inboxSwaps += 1; inboxDisclosures = disclosures(false); return origIbAppend(c); };
const ubWrap = mkEl();
const origUbAppend = ubWrap.appendChild.bind(ubWrap);
ubWrap.appendChild = (c) => { urgentSwaps += 1; return origUbAppend(c); };
const cl = mkEl();
const fb = mkEl();
const grid = mkEl();
grid.querySelector = (sel) => (sel === '.panel--queue-main' ? q : (sel === '.panel--recent-closed' ? cl : null));
const winListeners = {};
const docListeners = {};
const responses = [
  { open_total: 3, urgent_html: '<section class="urgent-banner">emg-1</section>', queue_html: '<section class="panel--queue-main"><div>q-v1</div></section>', inbox_html: '<section data-inbox-count="1" data-inbox-total="1"><div>i-v1</div></section>' },
  { open_total: 3, urgent_html: '<section class="urgent-banner">emg-1</section>', queue_html: '<section class="panel--queue-main"><div>q-v1</div></section>', inbox_html: '<section data-inbox-count="1" data-inbox-total="1"><div>i-v1</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v2</div></section>', inbox_html: '<section data-inbox-count="2" data-inbox-total="2"><div>i-v2</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v3</div></section>', inbox_html: '<section data-inbox-count="3" data-inbox-total="3"><div>i-v3</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v4</div></section>', inbox_html: '<section data-inbox-count="4" data-inbox-total="4"><div>i-v4</div></section>' },
  { open_total: 4, urgent_html: '<section class="urgent-banner">emg-2</section>', queue_html: '<section class="panel--queue-main"><div>q-v5</div></section>', inbox_html: '<section data-inbox-count="5" data-inbox-total="5"><div>i-v5</div></section>' },
];
global.window = {
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  dispatchEvent(ev) { (winListeners[ev.type] || []).forEach(fn => fn(ev)); },
  fetch(url) {
    fetched.push(url);
    const body = responses[Math.min(pollIdx++, responses.length - 1)];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  },
  DOMParser: function() {
    this.parseFromString = (html) => {
      const child = mkEl();
      child.className = 'panel--queue-main';
      child.innerHTML = html;
      child.appendChild(mkEl());
      const body = mkEl();
      body.appendChild(child);
      body.firstElementChild = child;
      return { body };
    };
  },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'feedback') return fb;
    if (id === 'urgent-banners') return ubWrap;
    return null;
  },
  querySelector(sel) {
    if (sel === '.view-tabs') return nav;
    if (sel === '.dashboard-grid') return grid;
    return null;
  },
  querySelectorAll() { return []; },
};
global.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
global.clearTimeout = () => {};
eval(src);
(async () => {
  const firstTimer = timers.shift();
  // 1) First 10s tick populates queue, inbox, urgent, and open_total=3
  firstTimer.fn();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterTick1 = { queueSwaps, inboxSwaps, urgentSwaps, openTab: casesTabCount.textContent };

  // 2) Second tick returns identical HTML -> zero extra DOM swaps
  timers.shift().fn();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterTick2 = { queueSwaps, inboxSwaps, urgentSwaps };

  // 3) User starts typing a draft in queue -> queue is busy, inbox is idle; trigger immediate dashboard:new-messages
  const draft = mkEl({ tagName: 'textarea', value: '正在输入回复草稿' });
  q.querySelectorAll = (sel) => (sel.indexOf('textarea') >= 0 ? [draft] : []);
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterEvent = { queueSwaps, inboxSwaps, urgentSwaps, openTab: casesTabCount.textContent, disclosuresOpen: inboxDisclosures.every(d => d.open) };

  // An open, untouched transfer form must survive refresh; closing it resumes updates.
  q.querySelectorAll = () => [];
  transferOpen = true;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterOpen = { queueSwaps, inboxSwaps };
  transferOpen = false;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterClose = { queueSwaps, inboxSwaps };
  // A modal opened after the fetch started must also keep its untouched form.
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  inboxModalOpen = true;
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const whileInboxOpen = { queueSwaps, inboxSwaps };
  inboxModalOpen = false;
  global.window.dispatchEvent({ type: 'dashboard:new-messages' });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const afterInboxClose = { queueSwaps, inboxSwaps };
  console.log(JSON.stringify({ delay: firstTimer.ms, afterTick1, afterTick2, afterEvent, afterOpen, afterClose, whileInboxOpen, afterInboxClose }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._LIBRARIAN_TABS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        res_js = json.loads(raw)
        self.assertEqual(res_js["delay"], 10000)
        self.assertEqual(res_js["afterTick1"]["openTab"], "3")
        self.assertGreater(res_js["afterTick1"]["queueSwaps"], 0)
        self.assertGreater(res_js["afterTick1"]["inboxSwaps"], 0)
        self.assertGreater(res_js["afterTick1"]["urgentSwaps"], 0)
        # Identical HTML produced zero DOM swaps on tick 2
        self.assertEqual(res_js["afterTick2"], {
            "queueSwaps": res_js["afterTick1"]["queueSwaps"],
            "inboxSwaps": res_js["afterTick1"]["inboxSwaps"],
            "urgentSwaps": res_js["afterTick1"]["urgentSwaps"],
        })
        # On tick 3 (via dashboard:new-messages), queue was busy (unsaved draft) so queueSwaps stayed unchanged,
        # while inbox and urgent banners updated and open_total refreshed to 4!
        self.assertEqual(res_js["afterEvent"]["queueSwaps"], res_js["afterTick2"]["queueSwaps"])
        self.assertGreater(res_js["afterEvent"]["inboxSwaps"], res_js["afterTick2"]["inboxSwaps"])
        self.assertGreater(res_js["afterEvent"]["urgentSwaps"], res_js["afterTick2"]["urgentSwaps"])
        self.assertEqual(res_js["afterEvent"]["openTab"], "4")
        self.assertTrue(res_js["afterEvent"]["disclosuresOpen"])
        self.assertEqual(res_js["afterOpen"]["queueSwaps"], res_js["afterEvent"]["queueSwaps"])
        self.assertGreater(res_js["afterOpen"]["inboxSwaps"], res_js["afterEvent"]["inboxSwaps"])
        self.assertGreater(res_js["afterClose"]["queueSwaps"], res_js["afterOpen"]["queueSwaps"])
        self.assertGreater(res_js["whileInboxOpen"]["queueSwaps"], res_js["afterClose"]["queueSwaps"])
        self.assertEqual(res_js["whileInboxOpen"]["inboxSwaps"], res_js["afterClose"]["inboxSwaps"])
        self.assertGreater(res_js["afterInboxClose"]["inboxSwaps"], res_js["whileInboxOpen"]["inboxSwaps"])

if __name__ == "__main__":
    unittest.main()
