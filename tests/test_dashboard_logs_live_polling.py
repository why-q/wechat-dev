from __future__ import annotations

import json
import unittest
from support_backend.dashboard_logs import LOGS_SCRIPT

if __package__:
    from tests._dashboard_logs_fixtures import (
        _DashboardLogsRenderTestsSupport,
    )
else:
    from _dashboard_logs_fixtures import (
        _DashboardLogsRenderTestsSupport,
    )

class DashboardLogsRenderTestsLivePolling(_DashboardLogsRenderTestsSupport):
    def test_logs_script_live_poll_burst_catches_up_without_skipping(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute LOGS_SCRIPT live poll test")

        chk = subprocess.run([node_bin, "--check"], input=LOGS_SCRIPT, text=True, capture_output=True)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(opts) {
  const fetchedUrls = [];
  const scheduledDelays = [];
  let scheduledCallback = null;
  let respIdx = 0;

  function makeEl(tag, attrs) {
    const listeners = {};
    return {
      tag: tag || 'div',
      attributes: Object.assign({}, attrs || {}),
      children: [],
      textContent: '',
      hidden: false,
      open: false,
      className: '',
      classList: { toggle() {}, add() {}, remove() {} },
      get firstChild() { return this.children[0] || null; },
      get childNodes() { return this.children; },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      trigger(ev) { (listeners[ev] || []).forEach((fn) => fn({})); },
      appendChild(c) { this.children.push(c); return c; },
      insertBefore(c, ref) {
        const idx = ref ? this.children.indexOf(ref) : -1;
        if (idx >= 0) this.children.splice(idx, 0, c);
        else this.children.push(c);
        return c;
      },
      querySelector(sel) {
        const m = /^\[data-log-id="(\d+)"\]$/.exec(sel || '');
        if (m) {
          return this.children.find((c) => c.getAttribute('data-log-id') === m[1]) || null;
        }
        return null;
      },
    };
  }

  const liveBtn = makeEl('button', {
    'data-feed-url': opts.feedUrl || '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': String(opts.initialLatestId),
    'data-order': opts.order || 'desc',
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch(url) {
      fetchedUrls.push(url);
      const payload = opts.responses[respIdx++];
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve(payload),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => {
    scheduledDelays.push(ms);
    scheduledCallback = fn;
    return scheduledDelays.length;
  };
  global.clearTimeout = () => {};

  eval(scriptSrc);

  return (async () => {
    liveBtn.trigger('click');
    for (let i = 0; i < 12; i++) await Promise.resolve();
    const afterFirstPollLatestId = liveBtn.getAttribute('data-latest-id');
    while (respIdx < opts.responses.length && scheduledCallback) {
      const fn = scheduledCallback;
      scheduledCallback = null;
      fn();
      for (let i = 0; i < 12; i++) await Promise.resolve();
    }
    return {
      fetchedUrls,
      scheduledDelays,
      afterFirstPollLatestId,
      finalLatestId: liveBtn.getAttribute('data-latest-id'),
      renderedIds: list.children.map((c) => parseInt(c.getAttribute('data-log-id'), 10)),
    };
  })();
}

function mkItems(start, end) {
  const out = [];
  for (let i = start; i <= end; i++) {
    out.push({
      log_id: i,
      level: 'info',
      level_badge: 'INFO',
      component: 'relay',
      component_label: '微信入站',
      event: 'evt.' + i,
      summary: 'log #' + i,
      time_utc8: '12-01 12:00:00.000',
      created_at_utc: '2026-12-01T04:00:00+00:00',
    });
  }
  return out;
}

(async () => {
  // 1. Burst of 80 logs (#101..#180) in desc view: page 1 returns 50 with has_more=true, latest_log_id=180
  const burstDesc = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    responses: [
      { latest_log_id: 180, has_more: true, total: 80, items: mkItems(101, 150) },
      { latest_log_id: 180, has_more: false, total: 30, items: mkItems(151, 180) },
    ],
  });

  // 2. Burst of 80 logs in asc view
  const burstAsc = await runScenario({
    initialLatestId: 100,
    order: 'asc',
    responses: [
      { latest_log_id: 180, has_more: true, total: 80, items: mkItems(101, 150) },
      { latest_log_id: 180, has_more: false, total: 30, items: mkItems(151, 180) },
    ],
  });

  // 3. Filtered view with no matching items and has_more=false -> advances to latest_log_id
  const filteredEmpty = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    feedUrl: '/dashboard/admin/logs/feed?level=error&order=asc',
    responses: [
      { latest_log_id: 240, has_more: false, total: 0, items: [] },
    ],
  });

  // 4. Defensive: has_more=true with empty items must neither skip cursor nor spin-loop
  const emptyHasMore = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    responses: [
      { latest_log_id: 240, has_more: true, total: 10, items: [] },
    ],
  });

  console.log(JSON.stringify({ burstDesc, burstAsc, filteredEmpty, emptyHasMore }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=LOGS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # 1. Burst (desc): first poll stops at 150 (NOT 180), schedules fast catch-up, renders all 80 in desc order
        burst_desc = out["burstDesc"]
        self.assertEqual(burst_desc["afterFirstPollLatestId"], "150")
        self.assertEqual(
            burst_desc["fetchedUrls"],
            [
                "/dashboard/admin/logs/feed?order=asc&after_id=100",
                "/dashboard/admin/logs/feed?order=asc&after_id=150",
            ],
        )
        self.assertLess(burst_desc["scheduledDelays"][0], 5000)
        self.assertEqual(burst_desc["scheduledDelays"][1], 5000)
        self.assertEqual(burst_desc["finalLatestId"], "180")
        self.assertEqual(burst_desc["renderedIds"], list(range(180, 100, -1)))

        # 2. Burst (asc): renders all 80 in asc order
        burst_asc = out["burstAsc"]
        self.assertEqual(burst_asc["finalLatestId"], "180")
        self.assertEqual(burst_asc["renderedIds"], list(range(101, 181)))

        # 3. Filtered empty (!has_more): safe to fast-forward cursor to latest_log_id=240
        self.assertEqual(out["filteredEmpty"]["finalLatestId"], "240")
        self.assertEqual(out["filteredEmpty"]["scheduledDelays"], [5000])

        # 4. Defensive empty + has_more=true: does not skip cursor and waits full 5s
        self.assertEqual(out["emptyHasMore"]["finalLatestId"], "100")
        self.assertEqual(out["emptyHasMore"]["scheduledDelays"], [5000])

    def test_logs_script_pause_race_and_500_node_dom_cap(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute LOGS_SCRIPT tests")

        chk = subprocess.run([node_bin, "--check"], input=LOGS_SCRIPT, text=True, capture_output=True)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function makeEl(tag, attrs) {
  const listeners = {};
  return {
    tag: tag || 'div',
    attributes: Object.assign({}, attrs || {}),
    children: [],
    textContent: '',
    hidden: false,
    open: false,
    className: '',
    classList: { toggle() {}, add() {}, remove() {} },
    get firstChild() { return this.children[0] || null; },
    get lastChild() { return this.children[this.children.length - 1] || null; },
    get childNodes() { return this.children; },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev) { (listeners[ev] || []).forEach((fn) => fn({})); },
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, c);
      else this.children.push(c);
      return c;
    },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      return c;
    },
    querySelector(sel) {
      const m = /^\[data-log-id="(\d+)"\]$/.exec(sel || '');
      if (m) {
        return this.children.find((c) => c.getAttribute('data-log-id') === m[1]) || null;
      }
      return null;
    },
  };
}

function mkItems(start, end) {
  const out = [];
  for (let i = start; i <= end; i++) {
    out.push({
      log_id: i,
      level: 'info',
      level_badge: 'INFO',
      component: 'relay',
      component_label: '微信入站',
      event: 'evt.' + i,
      summary: 'log #' + i,
      time_utc8: '12-01 12:00:00.000',
      created_at_utc: '2026-12-01T04:00:00+00:00',
    });
  }
  return out;
}

async function runPauseRace() {
  const scheduledDelays = [];
  let resolveFetch = null;
  let fetchCount = 0;

  const liveBtn = makeEl('button', {
    'data-feed-url': '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': '100',
    'data-order': 'desc',
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch() {
      fetchCount += 1;
      if (fetchCount === 1) {
        return new Promise((resolve) => { resolveFetch = resolve; });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ latest_log_id: 105, has_more: false, items: mkItems(101, 105) }),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { scheduledDelays.push(ms); return scheduledDelays.length; };
  global.clearTimeout = () => {};

  eval(scriptSrc);

  // Start live polling -> fetch is now in flight
  liveBtn.trigger('click');
  // User clicks pause BEFORE the in-flight fetch resolves
  liveBtn.trigger('click');
  // Now resolve the stale in-flight fetch with new data
  resolveFetch({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ latest_log_id: 103, has_more: false, items: mkItems(101, 103) }),
  });
  for (let i = 0; i < 12; i++) await Promise.resolve();

  const afterPause = {
    childCount: list.children.length,
    latestId: liveBtn.getAttribute('data-latest-id'),
    statusText: statusEl.textContent,
    scheduledCount: scheduledDelays.length,
    ariaPressed: liveBtn.getAttribute('aria-pressed'),
  };

  // Resuming later must still work (inFlight reset in finally)
  liveBtn.trigger('click');
  for (let i = 0; i < 12; i++) await Promise.resolve();
  return {
    afterPause,
    afterResumeCount: list.children.length,
    afterResumeLatestId: liveBtn.getAttribute('data-latest-id'),
  };
}

async function runDomCap(order) {
  const liveBtn = makeEl('button', {
    'data-feed-url': '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': '490',
    'data-order': order,
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  // Pre-seed 490 existing DOM items in matching order
  if (order === 'desc') {
    for (let i = 490; i >= 1; i--) {
      list.appendChild(makeEl('li', { 'data-log-id': String(i) }));
    }
  } else {
    for (let i = 1; i <= 490; i++) {
      list.appendChild(makeEl('li', { 'data-log-id': String(i) }));
    }
  }
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch() {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ latest_log_id: 520, has_more: false, items: mkItems(491, 520) }),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  eval(scriptSrc);
  liveBtn.trigger('click');
  for (let i = 0; i < 12; i++) await Promise.resolve();

  return {
    count: list.children.length,
    firstId: parseInt(list.firstChild.getAttribute('data-log-id'), 10),
    lastId: parseInt(list.lastChild.getAttribute('data-log-id'), 10),
  };
}

(async () => {
  const pauseRace = await runPauseRace();
  const capDesc = await runDomCap('desc');
  const capAsc = await runDomCap('asc');
  console.log(JSON.stringify({ pauseRace, capDesc, capAsc }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=LOGS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # Pause race: stale response resolving after pause must NOT mutate DOM, cursor, status, or timer
        pr = out["pauseRace"]
        self.assertEqual(pr["afterPause"]["childCount"], 0)
        self.assertEqual(pr["afterPause"]["latestId"], "100")
        self.assertEqual(pr["afterPause"]["statusText"], "")
        self.assertEqual(pr["afterPause"]["scheduledCount"], 0)
        self.assertEqual(pr["afterPause"]["ariaPressed"], "false")
        # Resuming afterwards still fetches and renders cleanly
        self.assertEqual(pr["afterResumeCount"], 5)
        self.assertEqual(pr["afterResumeLatestId"], "105")

        # 500-node DOM cap in desc mode: keeps 500 newest (#520..#21), drops oldest (#1..#20)
        self.assertEqual(out["capDesc"], {"count": 500, "firstId": 520, "lastId": 21})

        # 500-node DOM cap in asc mode: keeps 500 newest (#21..#520), drops oldest (#1..#20)
        self.assertEqual(out["capAsc"], {"count": 500, "firstId": 21, "lastId": 520})

if __name__ == "__main__":
    unittest.main()
