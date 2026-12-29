from __future__ import annotations

import base64
import unittest

if __package__:
    from tests._dashboard_eval_routes_fixtures import (
        _TestDashboardEvalRoutesSupport,
    )
else:
    from _dashboard_eval_routes_fixtures import (
        _TestDashboardEvalRoutesSupport,
    )

class TestDashboardEvalRoutesProgressClient(_TestDashboardEvalRoutesSupport):
    def test_eval_progress_script_embedded_on_all_tabs_and_starts_polling_after_soft_nav(self) -> None:
        import hashlib
        import json
        import re
        import shutil
        import subprocess
        from support_backend.dashboard import (
            _EVAL_PROGRESS_SCRIPT,
            _EVAL_SCRIPT_SHA256,
            _SOFT_NAV_SCRIPT,
        )

        expected_eval_sha = f"'sha256-{_EVAL_SCRIPT_SHA256}'"

        # 1) When idle, every /dashboard/eval tab and POST /dashboard/eval/sandbox embeds
        # _EVAL_PROGRESS_SCRIPT with its matching CSP hash while omitting #eval-live-progress.
        idle_responses: list[tuple[str, object]] = [
            (f"GET tab={tab}", self.client.get(f"/dashboard/eval?tab={tab}", headers=self.admin_headers))
            for tab in ("runs", "cases", "sandbox", "candidates")
        ]
        idle_responses.append(
            (
                "POST sandbox",
                self.client.post(
                    "/dashboard/eval/sandbox",
                    headers=self.admin_headers,
                    data={"question": "图书续借", "msg_type": "text", "fixture_kind": "none"},
                ),
            )
        )
        for label, resp in idle_responses:
            with self.subTest(endpoint=label):
                self.assertEqual(resp.status_code, 200)
                scripts = re.findall(r"<script>([\s\S]*?)</script>", resp.text)
                self.assertTrue(_EVAL_PROGRESS_SCRIPT in scripts, msg=f"{label} missing _EVAL_PROGRESS_SCRIPT")
                csp = resp.headers.get("content-security-policy", "")
                self.assertIn(expected_eval_sha, csp)
                for src in scripts:
                    digest = base64.b64encode(hashlib.sha256(src.encode("utf-8")).digest()).decode("ascii")
                    self.assertIn(f"'sha256-{digest}'", csp)
                self.assertNotIn('id="eval-live-progress"', resp.text)

        # 2) Start an active background eval job, load tab=cases first, then soft-navigate to tab=runs.
        self.workspace._running_job = {
            "job_id": "job-softnav-01",
            "layer": "e2e",
            "split": "dev",
            "total_cases": 20,
            "completed": 7,
            "pct": 35.0,
            "passed": 6,
            "failed": 1,
            "infra_errors": 0,
            "elapsed_seconds": 14.5,
            "eta_seconds": 27.0,
            "current_case_id": "eval_007",
            "current_question": "图书馆什么时候开馆？",
            "last_status": "pass",
            "last_stage_path": "tier1_preset",
            "last_duration_ms": 88.0,
            "recent_events": [
                {
                    "case_id": "eval_007",
                    "question": "图书馆什么时候开馆？",
                    "status": "pass",
                    "stage_path": "tier1_preset",
                    "duration_ms": 88.0,
                }
            ],
            "started_at_utc8": "2026-12-05 14:00:00",
            "status": "running",
            "error": "",
        }
        cases_resp = self.client.get("/dashboard/eval?tab=cases", headers=self.admin_headers)
        runs_resp = self.client.get("/dashboard/eval?tab=runs", headers=self.admin_headers)
        status_payload = self.client.get("/dashboard/eval/status", headers=self.admin_headers).json()

        self.assertEqual(cases_resp.status_code, 200)
        self.assertEqual(runs_resp.status_code, 200)
        self.assertNotIn('id="eval-live-progress"', cases_resp.text)
        self.assertIn('id="eval-live-progress" data-running="1"', runs_resp.text)

        # Every inline <script> on tab=cases must be permitted by its CSP header.
        cases_scripts = re.findall(r"<script>([\s\S]*?)</script>", cases_resp.text)
        cases_csp = cases_resp.headers.get("content-security-policy", "")
        for src in cases_scripts:
            digest = base64.b64encode(hashlib.sha256(src.encode("utf-8")).digest()).decode("ascii")
            self.assertIn(f"'sha256-{digest}'", cases_csp)

        page_scripts = [s for s in cases_scripts if s in (_SOFT_NAV_SCRIPT, _EVAL_PROGRESS_SCRIPT)]
        self.assertEqual(page_scripts, [_SOFT_NAV_SCRIPT, _EVAL_PROGRESS_SCRIPT])

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate eval soft-nav progress polling")

        harness = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));

function mkClassList() {
  const set = new Set();
  return {
    add(...xs) { xs.forEach((x) => set.add(x)); },
    remove(...xs) { xs.forEach((x) => set.delete(x)); },
    toggle(x, f) { const on = f === undefined ? !set.has(x) : !!f; if (on) set.add(x); else set.delete(x); return on; },
    contains(x) { return set.has(x); },
  };
}

function mkEl(tag, opts) {
  opts = opts || {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id: opts.id || '',
    className: opts.className || '',
    classList: mkClassList(),
    attributes: Object.assign({}, opts.attrs || {}),
    href: opts.href || '',
    textContent: opts.textContent || '',
    style: { props: {}, setProperty(k, v) { this.props[k] = v; } },
    parentNode: null,
    children: [],
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    hasAttribute(k) { return k in this.attributes; },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) { this.children.splice(idx, 1); child.parentNode = null; }
      return child;
    },
    matches(sel) {
      return sel.split(',').some((raw) => {
        const s = raw.trim();
        if (s === '.view-tabs a[href]') return this.tagName === 'A' && !!this.href && !!this.closest('.view-tabs');
        if (s === '.view-tabs' || s === '.view-tabs,.rag-tabs') return this.classList.contains('view-tabs');
        if (s === 'a[href]') return this.tagName === 'A' && !!this.href;
        if (s.startsWith('.')) return this.classList.contains(s.slice(1));
        return false;
      });
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelectorAll(sel) {
      const out = [];
      (function walk(node) {
        node.children.forEach((c) => {
          if (c.matches(sel)) out.push(c);
          walk(c);
        });
      })(this);
      return out;
    },
    findById(id) {
      if (this.id === id) return this;
      for (const c of this.children) {
        const hit = c.findById(id);
        if (hit) return hit;
      }
      return null;
    },
  };
  if (el.className) el.className.split(/\s+/).filter(Boolean).forEach((c) => el.classList.add(c));
  return el;
}

function buildMainFromHtml(html) {
  const main = mkEl('main', { id: 'main-content' });
  const tabs = mkEl('nav', { className: 'view-tabs' });
  tabs.appendChild(mkEl('a', { href: 'https://example.test/dashboard/eval?tab=runs' }));
  tabs.appendChild(mkEl('a', { href: 'https://example.test/dashboard/eval?tab=cases' }));
  main.appendChild(tabs);
  if (html.includes('id="eval-live-progress" data-running="1"')) {
    const box = mkEl('div', { id: 'eval-live-progress', attrs: { 'data-running': '1' } });
    box.appendChild(mkEl('span', { id: 'eval-prog-bar' }));
    box.appendChild(mkEl('strong', { id: 'eval-prog-label' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-time' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-pass' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-fail' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-infra' }));
    box.appendChild(mkEl('span', { id: 'eval-prog-last' }));
    box.appendChild(mkEl('ul', { id: 'eval-prog-feed' }));
    main.appendChild(box);
  }
  return main;
}

const mainEl = buildMainFromHtml(payload.casesHtml);
const winListeners = {};
const docListeners = {};
const fetched = [];
const swappedUrls = [];
const activeTimers = new Set();
let nextTimerId = 1;
let clearedCount = 0;

function updateLocation(url) {
  const u = new URL(url, 'https://example.test');
  global.location.href = u.href;
  global.location.origin = u.origin;
  global.location.pathname = u.pathname;
  global.location.search = u.search;
  global.location.hash = u.hash;
}

global.location = {
  href: 'https://example.test/dashboard/eval?tab=cases',
  origin: 'https://example.test',
  pathname: '/dashboard/eval',
  search: '?tab=cases',
  hash: '',
  assign(u) { updateLocation(u); },
};
global.history = { pushState(_st, _t, url) { updateLocation(url); } };
global.CustomEvent = function CustomEvent(type, init) {
  this.type = type;
  this.detail = init ? init.detail : null;
};
global.AbortController = function AbortController() {
  this.signal = {};
  this.abort = () => {};
};
global.DOMParser = function DOMParser() {
  this.parseFromString = (html) => {
    const parsedMain = buildMainFromHtml(html);
    return {
      title: '评测工作台',
      getElementById(id) { return id === 'main-content' ? parsedMain : null; },
    };
  };
};
global.setTimeout = (_fn, ms) => {
  if (ms === 1500) {
    const id = nextTimerId++;
    activeTimers.add(id);
    return id;
  }
  return 0;
};
global.clearTimeout = (id) => {
  if (activeTimers.delete(id)) clearedCount += 1;
};
global.fetch = (url) => {
  fetched.push(url);
  if (url === '/dashboard/eval/status') {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(payload.statusPayload),
    });
  }
  const html = url.includes('tab=runs') ? payload.runsHtml : payload.casesHtml;
  const fullUrl = new URL(url, 'https://example.test').href;
  return Promise.resolve({
    ok: true,
    status: 200,
    url: fullUrl,
    text: () => Promise.resolve(html),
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
  title: '评测工作台',
  getElementById(id) { return mainEl.findById(id); },
  createElement(tag) { return mkEl(tag); },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

// Execute scripts actually emitted by GET /dashboard/eval?tab=cases
payload.pageScripts.forEach((src) => eval(src));

async function flush() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function clickLink(target) {
  const ev = { defaultPrevented: false, button: 0, target, preventDefault() { this.defaultPrevented = true; } };
  (docListeners.click || []).forEach((fn) => fn(ev));
}

(async () => {
  await flush();
  const initialStatusPolls = fetched.filter((u) => u === '/dashboard/eval/status').length;
  const initialActiveTimers = activeTimers.size;

  // Click '评测报告' tab -> soft-nav swaps #main-content to tab=runs (without executing scripts from fetched HTML)
  const runsTab = mainEl.querySelectorAll('.view-tabs a[href]').find((a) => a.href.includes('tab=runs'));
  clickLink(runsTab);
  await flush();

  const afterRunsStatusPolls = fetched.filter((u) => u === '/dashboard/eval/status').length;
  const afterRunsActiveTimers = activeTimers.size;
  const progLabel = mainEl.findById('eval-prog-label') ? mainEl.findById('eval-prog-label').textContent : '';
  const progBarW = mainEl.findById('eval-prog-bar') ? mainEl.findById('eval-prog-bar').style.props['--w'] : '';
  const feedCount = mainEl.findById('eval-prog-feed') ? mainEl.findById('eval-prog-feed').children.length : 0;

  // Click '评测集管理' tab -> soft-nav swaps back to tab=cases and stops polling timer
  const casesTab = mainEl.querySelectorAll('.view-tabs a[href]').find((a) => a.href.includes('tab=cases'));
  clickLink(casesTab);
  await flush();

  console.log(JSON.stringify({
    initialStatusPolls,
    initialActiveTimers,
    swappedUrls,
    afterRunsStatusPolls,
    afterRunsActiveTimers,
    progLabel,
    progBarW,
    feedCount,
    timersAfterLeavingRuns: activeTimers.size,
    clearedCount,
  }));
})();
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps(
                {
                    "pageScripts": page_scripts,
                    "casesHtml": cases_resp.text,
                    "runsHtml": runs_resp.text,
                    "statusPayload": status_payload,
                }
            ),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        out = json.loads(raw)

        self.assertEqual(out["initialStatusPolls"], 0)
        self.assertEqual(out["initialActiveTimers"], 0)
        self.assertEqual(out["swappedUrls"], ["/dashboard/eval?tab=runs", "/dashboard/eval?tab=cases"])
        self.assertEqual(out["afterRunsStatusPolls"], 1)
        self.assertEqual(out["afterRunsActiveTimers"], 1)
        self.assertEqual(out["progLabel"], "已完成 7 / 20 题（35.0%）")
        self.assertEqual(out["progBarW"], "35.0%")
        self.assertEqual(out["feedCount"], 1)
        self.assertEqual(out["timersAfterLeavingRuns"], 0)
        self.assertEqual(out["clearedCount"], 1)

if __name__ == "__main__":
    unittest.main()
