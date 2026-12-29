from __future__ import annotations

import json
import subprocess
import unittest
from support_backend.dashboard_flow import FLOW_SCRIPT, resolve_flight_plan

if __package__:
    from tests._dashboard_flow_fixtures import (
        _DashboardFlowUnitTestsSupport,
    )
else:
    from _dashboard_flow_fixtures import (
        _DashboardFlowUnitTestsSupport,
    )

class DashboardFlowUnitTestsFlowScript(_DashboardFlowUnitTestsSupport):
    def test_flow_script_scroll_to_visualizer_runtime_behavior(self) -> None:
        seed_items = [
            resolve_flight_plan(
                {
                    "seq": 101,
                    "time_hms": "10:01:00",
                    "time_utc8": "12-04 10:01",
                    "message_text": "第一条：研讨室预约规则",
                    "excerpt": "第一条：研讨室预约规则",
                    "reply_text": "研讨室可提前三天在线预约。",
                    "filter_category": "question",
                    "filter_reason": "valid_text",
                    "stage_path": "tier2_short",
                    "decision_route": "public_qa",
                    "decision_confidence": 0.92,
                    "duration_ms": 820,
                    "section_title": "研讨室预约规则",
                    "outbound_status": "sent",
                }
            ),
            resolve_flight_plan(
                {
                    "seq": 102,
                    "time_hms": "10:00:00",
                    "time_utc8": "12-04 10:00",
                    "message_text": "第二条：图书馆周末几点开门",
                    "excerpt": "第二条：图书馆周末几点开门",
                    "reply_text": "周末 8:00 至 22:00 开放。",
                    "filter_category": "question",
                    "filter_reason": "valid_text",
                    "stage_path": "exact_alias",
                    "preset_id": "开馆时间",
                    "duration_ms": 15,
                    "outbound_status": "sent",
                }
            ),
        ]
        poll_item = resolve_flight_plan(
            {
                "seq": 103,
                "time_hms": "10:02:00",
                "time_utc8": "12-04 10:02",
                "message_text": "第三条：实时推送到达",
                "excerpt": "第三条：实时推送到达",
                "reply_text": "欢迎咨询图书馆智能客服。",
                "filter_category": "greeting",
                "filter_reason": "reader_greeting",
                "duration_ms": 8,
                "outbound_status": "sent",
            }
        )
        seed_payload = {
            "latest_seq": 102,
            "latest_run_id": 2,
            "snapshot_at_utc8": "2026-12-04 10:01:00",
            "active_batches": {"open": 0, "processing": 0, "queued": 0, "active_total": 0},
            "counts": {"gates": {}, "edges": {}},
            "items": seed_items,
        }
        poll_payload = {
            "latest_seq": 103,
            "latest_run_id": 3,
            "snapshot_at_utc8": "2026-12-04 10:02:00",
            "active_batches": {"open": 0, "processing": 0, "queued": 0, "active_total": 0},
            "counts": {"gates": {"gate_instant": 2}, "edges": {"e_in_flt": 3}},
            "items": [poll_item],
        }

        harness_js = r"""
const assert = require('assert');
const vm = require('vm');

const payload = JSON.parse(process.argv[1]);
const FLOW_SCRIPT = payload.flowScript;
const SEED = payload.seed;
const POLL_DATA = payload.pollData;

class MockClassList {
  constructor(el) {
    this.el = el;
    this.set = new Set();
  }
  _syncFromString(str) {
    this.set = new Set(String(str || '').trim().split(/\s+/).filter(Boolean));
  }
  add(...cls) {
    cls.forEach((c) => { if (c) this.set.add(c); });
  }
  remove(...cls) {
    cls.forEach((c) => this.set.delete(c));
  }
  contains(c) {
    return this.set.has(c);
  }
  toggle(c, force) {
    if (force === undefined) {
      if (this.set.has(c)) { this.set.delete(c); return false; }
      this.set.add(c); return true;
    }
    if (force) { this.set.add(c); return true; }
    this.set.delete(c); return false;
  }
  toString() {
    return Array.from(this.set).join(' ');
  }
}

class MockElement {
  constructor(tag, id) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.id = id || '';
    this.attrs = Object.create(null);
    this.children = [];
    this.parentNode = null;
    this.listeners = Object.create(null);
    this.hidden = false;
    this.type = '';
    this._text = '';
    this.classList = new MockClassList(this);
    this.style = {
      props: Object.create(null),
      setProperty(k, v) { this.props[k] = v; },
    };
    this._rect = { top: 0, bottom: 100, left: 0, right: 100, width: 100, height: 100 };
    this.scrollCalls = [];
  }
  get className() {
    return this.classList.toString();
  }
  set className(v) {
    this.classList._syncFromString(v);
    this.attrs['class'] = this.classList.toString();
  }
  get firstChild() {
    return this.children.length ? this.children[0] : null;
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v === undefined || v === null ? '' : v);
    this.children = [];
  }
  setAttribute(k, v) {
    const s = String(v);
    this.attrs[k] = s;
    if (k === 'class') this.classList._syncFromString(s);
    if (k === 'id') this.id = s;
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) {
      this.children.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, evt) {
    const list = (this.listeners[type] || []).slice();
    list.forEach((fn) => fn.call(this, evt || { preventDefault() {} }));
  }
  click() {
    this.dispatch('click', { preventDefault() {} });
  }
  getBoundingClientRect() {
    return Object.assign({}, this._rect);
  }
  scrollIntoView(arg) {
    this.scrollCalls.push(
      arg && typeof arg === 'object' ? Object.assign({}, arg) : arg
    );
  }
  getTotalLength() {
    return 120;
  }
  getPointAtLength(d) {
    return { x: Number(d || 0), y: 200 };
  }
  _matchesSingle(sel) {
    sel = sel.trim();
    if (!sel) return false;
    if (sel.startsWith('.')) {
      return this.classList.contains(sel.slice(1));
    }
    if (sel.startsWith('[')) {
      const m = /^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(sel);
      if (!m) return false;
      const val = this.getAttribute(m[1]);
      if (m[2] === undefined) return val !== null;
      return val === m[2];
    }
    return this.tagName.toLowerCase() === sel.toLowerCase();
  }
  _matches(sel) {
    return sel.split(',').some((part) => this._matchesSingle(part));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      node.children.forEach((c) => {
        if (c._matches(sel)) out.push(c);
        walk(c);
      });
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    const all = this.querySelectorAll(sel);
    return all.length ? all[0] : null;
  }
}

function createEnv(opts) {
  const byId = Object.create(null);
  function reg(tag, id, cls) {
    const el = new MockElement(tag, id);
    if (cls) el.className = cls;
    if (id) byId[id] = el;
    return el;
  }

  const panel = reg('section', 'flow-radar-panel', 'panel flow-panel');
  panel.setAttribute('data-feed-url', '/dashboard/flow/feed');
  panel.setAttribute('data-seed', JSON.stringify(opts.seed || SEED));
  panel._rect = opts.panelRect || { top: -360, bottom: 260, height: 620 };

  const stageWrap = reg('div', 'flow-stage-wrap', 'flow-stage-wrap');
  stageWrap._rect = opts.stageRect || { top: -300, bottom: 120, height: 420 };

  const svg = reg('svg', 'flow-radar-svg', 'flow-radar-svg');
  const trailsLayer = reg('g', 'flow-trails-layer');
  const pulsesLayer = reg('g', 'flow-pulses-layer');
  const aircraftLayer = reg('g', 'flow-aircraft-layer');
  svg.appendChild(trailsLayer);
  svg.appendChild(pulsesLayer);
  svg.appendChild(aircraftLayer);

  const edgeSpecs = [
    ['e_in_flt', 'inbound', 'filter'],
    ['e_flt_instant', 'filter', 'gate_instant'],
    ['e_flt_sch', 'filter', 'scheduler'],
    ['e_sch_t1a', 'scheduler', 'tier1a'],
    ['e_t1a_instant', 'tier1a', 'gate_instant'],
    ['e_sch_t1b', 'scheduler', 'tier1b'],
    ['e_t1b_t2', 'tier1b', 'tier2'],
    ['e_t2_rag', 'tier2', 'gate_rag'],
  ];
  edgeSpecs.forEach(([eid, from, to]) => {
    const g = new MockElement('g');
    g.className = 'flow-corridor';
    g.setAttribute('data-edge', eid);
    g.setAttribute('data-from', from);
    g.setAttribute('data-to', to);
    const p = new MockElement('path');
    p.className = 'flow-corridor-base';
    g.appendChild(p);
    svg.appendChild(g);
  });

  const nodeSpecs = [
    ['inbound', 80, 220, 'flow-hub', '微信入站'],
    ['filter', 218, 220, 'flow-hub', '前置过滤'],
    ['scheduler', 366, 220, 'flow-hub', '合批调度'],
    ['tier1a', 462, 134, 'flow-hub', 'Tier 1a 快道'],
    ['tier1b', 576, 234, 'flow-hub', 'Tier 1b 决策'],
    ['tier2', 720, 234, 'flow-hub', 'Tier 2 RAG'],
    ['gate_instant', 866, 110, 'flow-gate', '零延迟直返'],
    ['gate_rag', 866, 222, 'flow-gate', 'RAG 知识答复'],
  ];
  nodeSpecs.forEach(([nid, x, y, cls, lbl]) => {
    const g = new MockElement('g');
    g.className = cls;
    g.setAttribute('data-node', nid);
    g.setAttribute('data-x', String(x));
    g.setAttribute('data-y', String(y));
    const title = new MockElement('text');
    title.className = cls === 'flow-gate' ? 'flow-gate-title' : 'flow-hub-title';
    title.textContent = lbl;
    g.appendChild(title);
    svg.appendChild(g);
  });

  const stripList = reg('ol', 'flow-strip-list', 'flow-strip-list');
  const emptyNote = reg('p', 'flow-empty-note', 'flow-empty-note');
  const detailCard = reg('section', 'flow-detail-card', 'flow-detail-card');
  const statusWrap = reg('span', 'flow-live-status', 'flow-live-status');
  const statusText = reg('span', 'flow-live-status-text');
  const gateCount = new MockElement('text');
  gateCount.setAttribute('data-gate-count', 'gate_instant');
  gateCount.textContent = '1';
  svg.appendChild(gateCount);
  const summaryChip = reg('span', 'flow-strip-summary');
  const liveBtn = reg('button', 'flow-live-toggle');
  const replayBtn = reg('button', 'flow-replay-btn');
  const demoBtn = reg('button', 'flow-demo-btn');
  const speedGroup = reg('div', 'flow-speed-group');
  ['0.25', '1', '2'].forEach((sp) => {
    const b = new MockElement('button');
    b.className = 'flow-speed-btn';
    b.setAttribute('data-speed', sp);
    speedGroup.appendChild(b);
  });
  const filterChip = reg('span', 'flow-node-filter-chip');
  const filterText = reg('span', 'flow-node-filter-text');
  const filterClear = reg('button', 'flow-node-filter-clear');

  const topbar = new MockElement('header');
  topbar.className = 'workspace-topbar';
  topbar._rect = opts.topbarRect || { top: 0, bottom: 0, height: 0 };

  const timeouts = [];
  const intervals = [];
  const rafQueue = [];
  let nextTimerId = 1;
  let nextRafId = 1;
  let rafClock = 1000;
  const storage = Object.create(null);

  const documentMock = {
    hidden: false,
    documentElement: { clientHeight: opts.viewportHeight || 900 },
    getElementById(id) { return byId[id] || null; },
    querySelector(sel) {
      if (sel === '.workspace-topbar') return opts.hasTopbar === false ? null : topbar;
      return null;
    },
    createElement(tag) { return new MockElement(tag); },
    createElementNS(ns, tag) { return new MockElement(tag); },
    addEventListener() {},
  };

  const windowMock = {
    innerHeight: opts.viewportHeight || 900,
    matchMedia(q) {
      return {
        matches: Boolean(opts.reducedMotion) && String(q).indexOf('prefers-reduced-motion') >= 0,
      };
    },
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    addEventListener() {},
  };

  let fetchCount = 0;
  const sandbox = {
    window: windowMock,
    document: documentMock,
    console,
    encodeURIComponent,
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timeouts.push({ id, fn, delay, cleared: false });
      return id;
    },
    clearTimeout(id) {
      timeouts.forEach((t) => { if (t.id === id) t.cleared = true; });
    },
    setInterval(fn, delay) {
      const id = nextTimerId++;
      intervals.push({ id, fn, delay, cleared: false });
      return id;
    },
    clearInterval(id) {
      intervals.forEach((t) => { if (t.id === id) t.cleared = true; });
    },
    requestAnimationFrame(fn) {
      const id = nextRafId++;
      rafQueue.push({ id, fn, cancelled: false });
      return id;
    },
    cancelAnimationFrame(id) {
      rafQueue.forEach((r) => { if (r.id === id) r.cancelled = true; });
    },
    fetch(url) {
      fetchCount += 1;
      if (opts.fetch) return opts.fetch(new URL(url, 'https://dashboard.example').searchParams);
      return Promise.resolve({
        ok: true,
        status: 200,
        json() { return Promise.resolve(opts.pollData || POLL_DATA); },
      });
    },
  };

  vm.runInNewContext(FLOW_SCRIPT, sandbox);

  function flushTimeouts() {
    let guard = 0;
    while (timeouts.length && guard < 100) {
      guard += 1;
      const batch = timeouts.splice(0, timeouts.length);
      batch.forEach((t) => { if (!t.cleared) t.fn(); });
    }
  }

  function stepRaf(dtMs) {
    rafClock += Number(dtMs || 16);
    const batch = rafQueue.splice(0, rafQueue.length);
    batch.forEach((r) => { if (!r.cancelled && typeof r.fn === 'function') r.fn(rafClock); });
  }

  return {
    panel,
    stageWrap,
    svg,
    trailsLayer,
    pulsesLayer,
    aircraftLayer,
    stripList,
    detailCard,
    statusText,
    gateCount,
    replayBtn,
    demoBtn,
    speedGroup,
    filterClear,
    timeouts,
    intervals,
    flushTimeouts,
    stepRaf,
    getFetchCount: () => fetchCount,
  };
}

async function runAll() {
  // (a) Scrolled off-screen above -> smooth scrollIntoView + detail card updated
  {
    const env = createEnv({
      panelRect: { top: -360, bottom: 260, height: 620 },
      stageRect: { top: -300, bottom: 120, height: 420 },
      viewportHeight: 900,
    });
    const rows = env.stripList.querySelectorAll('.flow-strip-row');
    assert.strictEqual(rows.length, 2);
    assert.strictEqual(rows[1].tagName, 'BUTTON');
    assert.strictEqual(env.panel.scrollCalls.length, 0);
    rows[1].click();
    assert.strictEqual(env.stripList.querySelectorAll('details').length, 0, 'no inline disclosure after replay');
    assert.deepStrictEqual(env.panel.scrollCalls, [{ behavior: 'smooth', block: 'start' }]);
    assert(env.detailCard.textContent.includes('第二条：图书馆周末几点开门'));
    assert(env.detailCard.textContent.includes('周末 8:00 至 22:00 开放。'));
  }

  // (b) prefers-reduced-motion: reduce -> behavior: 'auto' AND flight animation still plays
  {
    const env = createEnv({
      panelRect: { top: -360, bottom: 260, height: 620 },
      stageRect: { top: -300, bottom: 120, height: 420 },
      viewportHeight: 900,
      reducedMotion: true,
    });
    // Boot playback must still schedule and launch flights under reduced motion
    assert(env.timeouts.length > 0, 'boot flights must be scheduled under prefers-reduced-motion');
    env.flushTimeouts();
    assert(env.aircraftLayer.children.length >= 2, 'boot flights must spawn aircraft under prefers-reduced-motion');
    assert(env.trailsLayer.children.length >= 2, 'boot flights must spawn contrails under prefers-reduced-motion');
    assert(env.pulsesLayer.children.length >= 1, 'boot flights must spawn pulses under prefers-reduced-motion');

    // Explicit row click uses instant 'auto' scroll AND immediately launches visible animation
    const rows = env.stripList.querySelectorAll('.flow-strip-row');
    const beforeCount = env.aircraftLayer.children.length;
    rows[1].click();
    assert.deepStrictEqual(env.panel.scrollCalls, [{ behavior: 'auto', block: 'start' }]);
    assert(env.detailCard.textContent.includes('第二条：图书馆周末几点开门'));
    assert(env.aircraftLayer.children.length >= 1, 'clicked row must display aircraft under prefers-reduced-motion');
    const lastPlane = env.aircraftLayer.children[env.aircraftLayer.children.length - 1];
    assert(
      String(lastPlane.getAttribute('transform') || '').startsWith('translate('),
      'newly launched aircraft must have initial translate transform'
    );
    const tf0 = lastPlane.getAttribute('transform');
    env.stepRaf(16);
    env.stepRaf(64);
    env.stepRaf(64);
    assert.notStrictEqual(lastPlane.getAttribute('transform'), tf0, 'aircraft must animate along corridor');

    // Demo wave ("模拟试飞") and replay recent ("重放最近") must also spawn aircraft under reduced motion
    env.demoBtn.click();
    env.flushTimeouts();
    assert(
      env.aircraftLayer.children.length > beforeCount,
      'demo wave must spawn simulated aircraft under prefers-reduced-motion'
    );
  }

  // (c) Panel and stage already fully visible in viewport -> no redundant scroll, immediate launch
  {
    const env = createEnv({
      panelRect: { top: 24, bottom: 720, height: 696 },
      stageRect: { top: 80, bottom: 520, height: 440 },
      viewportHeight: 900,
    });
    // Clear boot timers first so we isolate the row click
    env.timeouts.forEach((t) => { t.cleared = true; });
    const rows = env.stripList.querySelectorAll('.flow-strip-row');
    rows[1].click();
    assert.strictEqual(env.panel.scrollCalls.length, 0);
    assert(env.detailCard.textContent.includes('第二条：图书馆周末几点开门'));
    assert.strictEqual(env.aircraftLayer.children.length, 1, 'already-visible click must launch immediately');
  }

  // (g) Scrolled off-screen smooth scroll delays takeoff slightly so plane isn't missed mid-scroll
  {
    const env = createEnv({
      panelRect: { top: -360, bottom: 260, height: 620 },
      stageRect: { top: -300, bottom: 120, height: 420 },
      viewportHeight: 900,
    });
    env.timeouts.forEach((t) => { t.cleared = true; });
    const rows = env.stripList.querySelectorAll('.flow-strip-row');
    rows[1].click();
    assert.deepStrictEqual(env.panel.scrollCalls, [{ behavior: 'smooth', block: 'start' }]);
    assert(env.detailCard.textContent.includes('第二条：图书馆周末几点开门'));
    assert.strictEqual(env.aircraftLayer.children.length, 0, 'smooth scroll click should wait briefly before takeoff');
    env.flushTimeouts();
    assert.strictEqual(env.aircraftLayer.children.length, 1, 'aircraft must take off once smooth-scroll delay fires');
    const plane = env.aircraftLayer.children[0];
    assert.strictEqual(plane.getAttribute('transform'), 'translate(0.0,200.0)');
    env.stepRaf(16);
    env.stepRaf(64);
    assert.notStrictEqual(plane.getAttribute('transform'), 'translate(0.0,200.0)');
  }

  // (h) Clicking a landed message row that is already mid-flight restarts replay cleanly from start
  {
    const env = createEnv({
      panelRect: { top: 24, bottom: 720, height: 696 },
      stageRect: { top: 80, bottom: 520, height: 440 },
      viewportHeight: 900,
    });
    env.timeouts.forEach((t) => { t.cleared = true; });
    let rows = env.stripList.querySelectorAll('.flow-strip-row');
    rows[1].click();
    assert.strictEqual(env.aircraftLayer.children.length, 1);
    for (let i = 0; i < 6; i += 1) env.stepRaf(64);
    const midTransform = env.aircraftLayer.children[0].getAttribute('transform');
    assert.notStrictEqual(midTransform, 'translate(0.0,200.0)');

    // Clicking the same row again must replace the mid-flight plane and restart at segment 0
    rows = env.stripList.querySelectorAll('.flow-strip-row');
    rows[1].click();
    assert.strictEqual(env.aircraftLayer.children.length, 1, 're-clicking same landed row must replace active flight');
    assert.strictEqual(
      env.aircraftLayer.children[0].getAttribute('transform'),
      'translate(0.0,200.0)',
      're-clicked landed row must restart from start of corridor'
    );
  }

  // (d) Sticky .workspace-topbar overlaps #flow-radar-panel -> DOES call scrollIntoView
  {
    const env = createEnv({
      panelRect: { top: 10, bottom: 680, height: 670 },
      stageRect: { top: 66, bottom: 500, height: 434 },
      topbarRect: { top: 0, height: 52, bottom: 52 },
      viewportHeight: 900,
    });
    const rows = env.stripList.querySelectorAll('.flow-strip-row');
    rows[1].click();
    assert.deepStrictEqual(env.panel.scrollCalls, [{ behavior: 'smooth', block: 'start' }]);
  }

  // (e) Clicking "重放此消息轨迹" inside #flow-detail-card when scrolled down -> calls scrollIntoView
  {
    const env = createEnv({
      panelRect: { top: -360, bottom: 260, height: 620 },
      stageRect: { top: -300, bottom: 120, height: 420 },
      viewportHeight: 900,
    });
    const detailBtns = env.detailCard.querySelectorAll('button');
    const replayDetailBtn = detailBtns.find((b) => b.textContent === '重放此消息轨迹');
    assert(replayDetailBtn, 'expected replay button inside #flow-detail-card');
    replayDetailBtn.click();
    assert.deepStrictEqual(env.panel.scrollCalls, [{ behavior: 'smooth', block: 'start' }]);
  }

  // (f) Boot animation, background pollFeed, toolbar controls, and node selection do NOT scroll
  {
    const env = createEnv({
      panelRect: { top: -360, bottom: 260, height: 620 },
      stageRect: { top: -300, bottom: 120, height: 420 },
      viewportHeight: 900,
    });
    // Boot animation timers
    env.flushTimeouts();
    assert.strictEqual(env.panel.scrollCalls.length, 0);

    // Background pollFeed arrival
    assert.strictEqual(env.intervals.length, 1);
    env.intervals[0].fn();
    await new Promise((r) => setImmediate(r));
    env.flushTimeouts();
    assert.strictEqual(env.getFetchCount(), 1);
    assert(env.stripList.textContent.includes('第三条：实时推送到达'));
    assert(env.detailCard.textContent.includes('第三条：实时推送到达'));
    assert.strictEqual(env.panel.scrollCalls.length, 0);

    // Top toolbar controls & SVG node filter must also never auto-scroll
    env.replayBtn.click();
    env.flushTimeouts();
    env.demoBtn.click();
    env.flushTimeouts();
    const speedBtn = env.speedGroup.querySelector('.flow-speed-btn');
    assert(speedBtn);
    speedBtn.click();
    const hubNode = env.svg.querySelector('[data-node="inbound"]');
    assert(hubNode);
    hubNode.click();
    env.filterClear.click();
    assert.strictEqual(env.panel.scrollCalls.length, 0);
  }

  // An in-place delivery update must refresh the selected detail without a new flight.
  {
    const sending = {...SEED.items[0], outbound_status: 'sending', outbound_label: '发送中', outbound_cls: 'ochre'};
    const unknown = {...sending, outbound_status: 'unknown', outbound_label: '发送结果未确认'};
    const env = createEnv({
      panelRect: { top: 20, bottom: 640, height: 620 },
      stageRect: { top: 80, bottom: 500, height: 420 },
      viewportHeight: 900,
      seed: {...SEED, items: [sending]},
      pollData: {...SEED, items: [unknown]},
    });
    assert(env.detailCard.textContent.includes('发送中'));
    env.intervals[0].fn();
    await new Promise((r) => setImmediate(r));
    assert(env.stripList.textContent.includes('发送结果未确认'));
    assert(env.detailCard.textContent.includes('发送结果未确认'));
  }

  // A failed continuation must resume, even when the history refresh is due.
  {
    const arrived = (seq) => ({...POLL_DATA.items[0], seq, excerpt: `突发消息 ${seq}`, message_text: `突发消息 ${seq}`});
    const empty = {latest_seq: 102, latest_run_id: 2, has_more: false, items: []};
    const page = {latest_seq: 104, latest_run_id: 4, has_more: true, next_page_after_seq: 103,
      items: [{...arrived(99), run_id: 3}, arrived(103)]};
    const updated = {...arrived(104), outbound_status: 'unknown', outbound_label: '发送结果未确认', outbound_cls: 'urgent'};
    const history = {latest_seq: 105, latest_run_id: 5, counts: {gates: {gate_instant: 7}}, items: [arrived(105), updated]};
    const replies = [empty, empty, empty, page, null,
      {...page, has_more: false, items: [arrived(104)]}, history,
      {...empty, latest_seq: 105, latest_run_id: 5, items: [arrived(105)]}];
    const requests = [];
    const env = createEnv({
      seed: {...SEED, items: [...SEED.items].reverse()},
      fetch(query) {
        requests.push(Object.fromEntries(query));
        const data = replies.shift();
        return Promise.resolve({ok: !!data, status: data ? 200 : 503, json: () => Promise.resolve(data)});
      },
    });
    env.timeouts.forEach((t) => { t.cleared = true; });
    async function tick() {
      env.intervals[0].fn();
      await new Promise((r) => setImmediate(r));
      env.flushTimeouts();
    }
    for (let i = 0; i < 4; i += 1) await tick();
    assert(env.statusText.textContent.includes('轮询异常'));
    const rows = env.stripList.querySelectorAll('.flow-strip-item');
    assert.deepStrictEqual(rows.map((row) => row.getAttribute('data-seq')), ['103', '102', '101', '99']);
    assert.strictEqual(env.gateCount.textContent, '1');
    assert.strictEqual(env.aircraftLayer.children.length, 2);

    await tick();
    assert.deepStrictEqual(requests[4], {limit: '20', after_seq: '102', after_run_id: '2',
      through_seq: '104', through_run_id: '4', page_after_seq: '103'});
    assert.deepStrictEqual(requests[5], requests[4]);
    assert.deepStrictEqual(requests[6], {limit: '20'});
    assert(env.stripList.textContent.includes('突发消息 104'));
    assert(!env.stripList.textContent.includes('突发消息 105'));
    assert(env.detailCard.textContent.includes('发送结果未确认'));
    assert.strictEqual(env.gateCount.textContent, '7');
    assert.strictEqual(env.aircraftLayer.children.length, 3);

    await tick();
    assert.strictEqual(requests[7].after_seq, '104');
    assert.strictEqual(requests[7].after_run_id, '4');
    assert(env.stripList.textContent.includes('突发消息 105'));
    assert.strictEqual(env.gateCount.textContent, '7');
  }
}

runAll().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""

        proc = subprocess.run(
            [
                "node",
                "-e",
                harness_js,
                json.dumps(
                    {
                        "flowScript": FLOW_SCRIPT,
                        "seed": seed_payload,
                        "pollData": poll_payload,
                    },
                    ensure_ascii=False,
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"Node runtime verification failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

if __name__ == "__main__":
    unittest.main()
