"""Unit and ASGI route tests for the standalone live airport flight-map page (/dashboard/flow)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit
import xml.etree.ElementTree as ET

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_DRAFT_PRESET
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_flow import (
    FLOW_EDGE_BY_ID,
    FLOW_EXTRA_CSS,
    FLOW_FEED_PATH,
    FLOW_GATE_BY_ID,
    FLOW_HUB_BY_ID,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
    _STAGE_SPECS,
    build_flow_feed_payload,
    compute_corridor_counts,
    render_flow_radar_panel,
    resolve_flight_plan,
)
from support_backend.filters import GRAY_ENROLL_ADDED_REPLY, FilterDecision, classify_message


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class DashboardFlowUnitTests(unittest.TestCase):
    def _assert_contiguous_plan(self, plan: dict[str, object]) -> None:
        all_nodes = set(FLOW_HUB_BY_ID) | set(FLOW_GATE_BY_ID)
        waypoints = plan["waypoints"]
        edges = plan["edges"]
        assert isinstance(waypoints, list) and isinstance(edges, list)
        self.assertGreaterEqual(len(waypoints), 2)
        self.assertEqual(len(edges), len(waypoints) - 1)
        for nid in waypoints:
            self.assertIn(nid, all_nodes)
        for idx, eid in enumerate(edges):
            self.assertIn(eid, FLOW_EDGE_BY_ID)
            edge = FLOW_EDGE_BY_ID[eid]
            self.assertEqual(edge["from"], waypoints[idx])
            self.assertEqual(edge["to"], waypoints[idx + 1])

    def test_every_filter_category_and_stage_path_resolves_to_valid_contiguous_corridor(self) -> None:
        for cat, expected_gate in (
            ("invalid", "gate_silent"),
            ("unsupported", "gate_silent"),
            ("greeting", "gate_instant"),
            ("feedback", "gate_instant"),
            ("gray_enroll", "gate_instant"),
            ("emergency", "gate_emergency"),
            ("human_request", "gate_staff"),
        ):
            plan = resolve_flight_plan({"seq": 1, "filter_category": cat})
            self.assertEqual(plan["status"], "landed")
            self.assertEqual(plan["gate_id"], expected_gate)
            self._assert_contiguous_plan(plan)

        for stage_path in _STAGE_SPECS:
            plan = resolve_flight_plan(
                {"seq": 2, "filter_category": "question", "stage_path": stage_path}
            )
            self.assertEqual(plan["status"], "landed", msg=stage_path)
            self.assertIn(plan["gate_id"], FLOW_GATE_BY_ID, msg=stage_path)
            self._assert_contiguous_plan(plan)

        holding_sch = resolve_flight_plan(
            {"seq": 3, "filter_category": "question", "batch_status": "open"}
        )
        self.assertEqual(holding_sch["status"], "in_flight")
        self.assertEqual(holding_sch["hold_node"], "scheduler")
        self._assert_contiguous_plan(holding_sch)

        holding_t1b = resolve_flight_plan(
            {"seq": 4, "filter_category": "question", "batch_status": "processing"}
        )
        self.assertEqual(holding_t1b["status"], "in_flight")
        self.assertEqual(holding_t1b["hold_node"], "tier1b")
        self._assert_contiguous_plan(holding_t1b)

        unknown_plan = resolve_flight_plan(
            {"seq": 5, "filter_category": "question", "stage_path": "future_experimental_stage"}
        )
        self.assertEqual(unknown_plan["status"], "landed")
        self._assert_contiguous_plan(unknown_plan)

    def test_explicit_handoff_is_counted_in_both_dashboard_views(self) -> None:
        from support_backend.dashboard_charts import render_admin_overview

        with tempfile.TemporaryDirectory() as root, SupportStore(Path(root) / "support.db") as store:
            pipeline = SupportPipeline(store)
            pipeline.ingest_sync({"to_user": "library", "from_user": "reader", "msg_type": "text",
                                  "content": "人工", "msg_id": "ask-staff"})
            counts = build_flow_feed_payload(store.list_flow_events())["counts"]
            self.assertEqual(counts["gates"]["gate_staff"], 1)
            self.assertEqual(counts["edges"]["e_flt_handoff"], 1)
            self.assertEqual(counts["hubs"]["scheduler"], 0)
            analytics = store.dashboard_admin_analytics()
            self.assertEqual(analytics["filter_7d"]["total_non_gray"], 1)
            self.assertIn("人工请求1条", render_admin_overview(analytics, reply_mode_text="影子模式"))

    def test_corridor_counts_svg_xml_speed_controls_in_place_detail_and_xss_escaping(self) -> None:
        counts = compute_corridor_counts(
            {"question": 5, "greeting": 2, "emergency": 1, "invalid": 1},
            {"exact_alias": 1, "tier2_short": 2, "decision_staff": 1},
        )
        self.assertEqual(counts["gates"]["gate_instant"], 3)
        self.assertEqual(counts["gates"]["gate_rag"], 2)
        self.assertEqual(counts["gates"]["gate_staff"], 1)
        self.assertEqual(counts["gates"]["gate_emergency"], 1)
        self.assertEqual(counts["gates"]["gate_silent"], 1)
        self.assertEqual(counts["edges"]["e_in_flt"], 9)

        payload = build_flow_feed_payload(
            {
                "snapshot_at_utc8": "2026-12-03 09:10:00",
                "latest_seq": 7,
                "latest_run_id": 3,
                "active_batches": {"open": 0, "processing": 1, "queued": 0, "active_total": 1},
                "filter_counts_7d": {"question": 2, "greeting": 1},
                "stage_counts_7d": {"tier2_short": 1},
                "items": [
                    {
                        "seq": 7,
                        "time_hms": "09:09:58",
                        "time_utc8": "12-03 09:09",
                        "reader_tag": "r#abcd1234",
                        "msg_type": "text",
                        "message_text": '<script>alert("xss")</script>',
                        "excerpt": '<script>alert("xss")</script>',
                        "reply_text": "可通过公众号预约研讨室。",
                        "filter_category": "question",
                        "stage_path": "tier2_short",
                        "section_title": "<b>预约规则</b>",
                        "outbound_status": "sent",
                    }
                ],
            }
        )
        html_out = render_flow_radar_panel(payload)
        self.assertNotIn("<script>alert", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        self.assertIn("可通过公众号预约研讨室。", html_out)
        # Speed selector controls present
        for sp in ("0.25", "0.5", "1", "2", "4"):
            self.assertIn(f'data-speed="{sp}"', html_out)
        # No cryptic callsigns, no fullscreen button, and no cross-tab navigation links inside the flow panel
        self.assertNotIn("FLT-0007", html_out)
        self.assertNotIn("flow-expand-btn", html_out)
        self.assertNotIn("/dashboard/admin/logs", html_out)
        self.assertNotIn("/dashboard/librarian", html_out)
        self.assertNotIn("innerHTML", FLOW_SCRIPT)

        svg_match = re.search(r"<svg\b.*?</svg>", html_out, re.DOTALL)
        self.assertIsNotNone(svg_match)
        assert svg_match is not None
        root = ET.fromstring(svg_match.group(0))
        self.assertTrue(root.tag.endswith("svg"))

    def test_resolve_flight_plan_masks_gray_enroll_keyword(self) -> None:
        secret_kw = "STU_BETA_2026"
        plan = resolve_flight_plan(
            {
                "seq": 11,
                "filter_category": "gray_enroll",
                "filter_reason": "gray_allowlist_keyword",
                "message_text": secret_kw,
                "excerpt": secret_kw,
                "reply_text": GRAY_ENROLL_ADDED_REPLY,
                "outbound_status": "sent",
            }
        )
        self.assertEqual(plan["message_text"], "灰度名单口令消息，内容不展示")
        self.assertEqual(plan["excerpt"], "灰度名单口令消息，内容不展示")
        self.assertNotIn(secret_kw, json.dumps(plan, ensure_ascii=False))

        payload = build_flow_feed_payload(
            {
                "snapshot_at_utc8": "2026-12-03 09:10:00",
                "latest_seq": 11,
                "latest_run_id": 0,
                "active_batches": {"open": 0, "processing": 0, "queued": 0, "active_total": 0},
                "filter_counts_7d": {"gray_enroll": 1},
                "stage_counts_7d": {},
                "items": [
                    {
                        "seq": 11,
                        "time_hms": "09:10:00",
                        "time_utc8": "12-03 09:10",
                        "reader_tag": "r#abcd1234",
                        "msg_type": "text",
                        "message_text": secret_kw,
                        "excerpt": secret_kw,
                        "reply_text": GRAY_ENROLL_ADDED_REPLY,
                        "filter_category": "gray_enroll",
                        "filter_reason": "gray_allowlist_keyword",
                        "outbound_status": "sent",
                    }
                ],
            }
        )
        html_out = render_flow_radar_panel(payload)
        self.assertIn("灰度名单口令消息，内容不展示", html_out)
        self.assertNotIn(secret_kw, json.dumps(payload, ensure_ascii=False))
        self.assertNotIn(secret_kw, html_out)

    def test_flow_scroll_css_rules_and_strip_hint(self) -> None:
        self.assertIn("scroll-margin-top: 16px;", FLOW_EXTRA_CSS)
        self.assertRegex(
            FLOW_EXTRA_CSS,
            r"\.sidebar-toggle-input:checked\s*~\s*\.workspace\s+\.flow-panel\s*\{[^}]*scroll-margin-top:\s*64px;",
        )
        self.assertRegex(
            FLOW_EXTRA_CSS,
            r"@media\s*\(max-width:\s*960px\)\s*\{[^}]*\.flow-panel\s*\{[^}]*scroll-margin-top:\s*64px;",
        )
        html_out = render_flow_radar_panel({"items": []})
        self.assertIn(
            "最近进港消息明细（点击任意消息自动回到航图重放并查看详情）",
            html_out,
        )
        self.assertNotIn(
            "最近进港消息明细（点击任意消息原地重放与查看详情）",
            html_out,
        )

    def test_flow_reduced_motion_css_preserves_essential_radar_animations(self) -> None:
        reduced_block = re.search(
            r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.*)\}\s*$",
            FLOW_EXTRA_CSS,
            re.DOTALL,
        )
        self.assertIsNotNone(reduced_block)
        assert reduced_block is not None
        block = reduced_block.group(1)
        self.assertNotIn("animation: none", block)
        self.assertRegex(block, r"\.flow-live-dot\s*\{[^}]*animation-duration:\s*2\.2s\s*!important;")
        self.assertRegex(
            block,
            r"\.flow-corridor\.is-busy\s+\.flow-corridor-flow\s*\{[^}]*animation-duration:\s*var\(--flow-airway-dur\)\s*!important;",
        )
        self.assertRegex(
            block,
            r"\.flow-hold-orbit\.is-holding\s*\{[^}]*animation-duration:\s*var\(--flow-orbit-dur\)\s*!important;",
        )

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


class DashboardFlowStoreAndRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SupportStore(Path(self._tmp.name) / "flow.sqlite")
        self.addCleanup(self.store.close)
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-pw",
                librarian_password="lib-secret-pw",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        # A database-backed librarian needs an explicit department for reader-data routes.
        self.store.create_dashboard_user(
            username="circulation_librarian",
            display_name="流通馆员",
            password="lib-secret-pw",
            role="librarian",
            department="circulation",
        )
        self.client = _ASGIClient(self.app)
        self.admin_hdr = {"authorization": _basic_auth("admin", "admin-secret-pw")}
        self.lib_hdr = {"authorization": _basic_auth("circulation_librarian", "lib-secret-pw")}

    def test_flow_reply_keeps_full_paragraphs_and_recovers_legacy_preview(self) -> None:
        result = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "reader", "msg_type": "text", "msg_id": "long", "content": "如何预约？"},
            FilterDecision(category="question", reason="valid_text", normalized_text="如何预约？"),
        )
        assert result.batch is not None
        batch_id = result.batch.batch_id
        reply = "研讨室预约规则。" * 64 + "\n\n末段 <说明>"
        for saved in (reply, reply[:160]):
            self.store.record_triage_run(
                batch_id=batch_id, account_id="gh_acc", reader_id="reader", generation=1,
                clarified_already=False, stage_path="tier2_long", reply_preview=saved,
            )
            if saved != reply:
                self.store.record_outbound_reply(
                    account_id="gh_acc", reader_id="reader", trigger_kind="tier2_long",
                    trigger_ref_id=batch_id, content=reply, delivery_mode="shadow", status="shadow",
                )
            feed = self.client.request("GET", FLOW_FEED_PATH, headers=self.admin_hdr)
            item = json.loads(feed.text)["items"][0]
            self.assertEqual(item["reply_text"], reply)
            self.assertEqual(item["reply_excerpt"], reply[:95] + "…")
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=self.admin_hdr)
            self.assertIn("\n\n末段 &lt;说明&gt;", page.text)
            hidden = self.store.list_flow_events(include_content=False)["items"][0]
            self.assertEqual((hidden["reply_text"], hidden["reply_excerpt"]), ("", ""))

    def test_store_flow_events_rich_details_privacy_and_incremental_polling(self) -> None:
        self.store.merge_enabled = False
        secret_openid = "oSecretOpenID_DoNotExpose_999"
        # Menu event excluded
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "event", "event": "VIEW", "content": ""},
            FilterDecision(category="unsupported", reason="event", normalized_text=""),
        )
        # Greeting message captures outbound reply content even without triage_runs
        g_res = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-g", "content": "早上好呀"},
            FilterDecision(category="greeting", reason="reader_greeting", normalized_text="早上好呀"),
        )
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id=secret_openid,
            trigger_kind="greeting",
            trigger_ref_id=g_res.seq,
            content="您好！欢迎咨询图书馆智能客服。",
            delivery_mode="live",
            status="sent",
        )
        # Invalid noise message must never collide with outbound replies
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-inv", "content": "..."},
            FilterDecision(category="invalid", reason="punctuation_only", normalized_text="..."),
        )
        # Question starts in-flight (immediate-preempt -> processing -> tier1b hold)
        q_res = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-q1", "content": "研讨室怎么预约"},
            FilterDecision(category="question", reason="valid_text", normalized_text="研讨室怎么预约"),
        )
        assert q_res.batch is not None
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id=secret_openid,
            trigger_kind="tier2_short",
            trigger_ref_id=q_res.batch.batch_id,
            content="可通过微信公众号预约研讨室。",
            delivery_mode="live",
            status="sent",
        )

        initial = build_flow_feed_payload(self.store.list_flow_events(limit=20))
        serialized = json.dumps(initial, ensure_ascii=False)
        self.assertNotIn(secret_openid, serialized)
        self.assertNotIn("gh_acc", serialized)

        self.assertEqual(len(initial["items"]), 3)
        by_seq = {it["seq"]: it for it in initial["items"]}
        self.assertEqual(by_seq[g_res.seq]["reply_text"], "您好！欢迎咨询图书馆智能客服。")
        self.assertEqual(by_seq[q_res.seq]["status"], "in_flight")
        self.assertEqual(by_seq[q_res.seq]["hold_node"], "tier1b")
        invalid_item = [it for it in initial["items"] if it["filter_category"] == "invalid"][0]
        self.assertEqual(invalid_item["gate_id"], "gate_silent")
        self.assertEqual(invalid_item["outbound_status"], "")
        self.assertEqual(invalid_item["reply_text"], "")

        prev_seq = initial["latest_seq"]
        prev_run = initial["latest_run_id"]
        self.store.record_triage_run(
            batch_id=q_res.batch.batch_id,
            account_id="gh_acc",
            reader_id=secret_openid,
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.91,
            decision_duration_ms=840,
            section_title="研讨室预约规则",
            reply_preview="可通过微信公众号预约研讨室。",
        )
        delta = build_flow_feed_payload(
            self.store.list_flow_events(after_seq=prev_seq, after_run_id=prev_run, limit=20)
        )
        self.assertEqual(len(delta["items"]), 1)
        landed = delta["items"][0]
        self.assertEqual(landed["seq"], q_res.seq)
        self.assertEqual(landed["status"], "landed")
        self.assertEqual(landed["gate_id"], "gate_rag")
        self.assertEqual(landed["message_text"], "研讨室怎么预约")
        self.assertEqual(landed["reply_text"], "可通过微信公众号预约研讨室。")
        self.assertEqual(landed["outbound_status"], "sent")

        empty_delta = build_flow_feed_payload(
            self.store.list_flow_events(
                after_seq=delta["latest_seq"], after_run_id=delta["latest_run_id"], limit=20
            )
        )
        self.assertEqual(empty_delta["items"], [])

    def test_feed_pages_bursts_of_messages_and_triage_in_one_fixed_window(self) -> None:
        self.store.merge_enabled = False

        def ingest(msg_id, category="greeting", *, msg_type="text"):
            return self.store.ingest_event(
                {"to_user": "gh_synthetic", "from_user": msg_id, "msg_type": msg_type,
                 "event": "VIEW" if msg_type == "event" else "", "msg_id": msg_id, "content": msg_id},
                FilterDecision(category=category, reason="valid_text", normalized_text=msg_id),
            )

        def triage(event, stage="exact_alias"):
            assert event.batch is not None
            return self.store.record_triage_run(
                batch_id=event.batch.batch_id, account_id=event.batch.account_id,
                reader_id=event.batch.reader_id, generation=1, clarified_already=False, stage_path=stage,
            )

        def feed(**params):
            resp = self.client.request(
                "GET", f"{FLOW_FEED_PATH}?{urlencode({'limit': 20, **params})}", headers=self.admin_hdr,
            )
            self.assertEqual(resp.status_code, 200)
            return json.loads(resp.text)

        questions = [ingest(f"question-{i}", "question") for i in range(43)]
        history = feed()
        self.assertEqual([it["seq"] for it in history["items"]], [ev.seq for ev in questions[-20:]][::-1])
        self.assertEqual(history["counts"]["edges"]["e_in_flt"], len(questions))
        cursors = {"after_seq": history["latest_seq"], "after_run_id": history["latest_run_id"]}
        expected = {ev.seq: triage(ev) for ev in reversed(questions)}
        expected.update((ingest(f"hello-{i}").seq, None) for i in range(43))
        new_question = ingest("new-question", "question")
        expected[new_question.seq] = triage(new_question)
        ignored = ingest("menu-view", "unsupported", msg_type="event")

        first = feed(**cursors)
        self.assertTrue(first.get("has_more"))
        window = {"through_seq": first["latest_seq"], "through_run_id": first["latest_run_id"]}
        self.assertEqual(window, {"through_seq": new_question.seq, "through_run_id": expected[new_question.seq]})
        late = ingest("late-hello")
        late_run_id = triage(questions[-1], "tier2_short")

        rows = []
        page = first
        for offset in range(0, len(expected), 20):
            self.assertNotIn("counts", page)
            self.assertEqual((page["latest_seq"], page["latest_run_id"]), tuple(window.values()))
            self.assertEqual(len(page["items"]), min(20, len(expected) - offset))
            rows.extend((it["seq"], it["run_id"]) for it in page["items"])
            has_more = offset + 20 < len(expected)
            self.assertEqual(page["has_more"], has_more)
            if has_more:
                page = feed(**cursors, **window, page_after_seq=page["next_page_after_seq"])
        self.assertEqual(rows, sorted(expected.items()))
        self.assertNotIn(ignored.seq, dict(rows))

        next_poll = feed(after_seq=window["through_seq"], after_run_id=window["through_run_id"], limit=2)
        self.assertFalse(next_poll["has_more"])
        self.assertEqual(
            [(it["seq"], it["run_id"]) for it in next_poll["items"]],
            [(questions[-1].seq, late_run_id), (late.seq, None)],
        )
        empty = feed(after_seq=late.seq, after_run_id=late_run_id)
        self.assertEqual((empty["items"], empty["has_more"]), ([], False))
        refreshed = feed()
        self.assertEqual(refreshed["counts"]["gates"]["gate_rag"], 1)
        # The shared inbound corridor counts both the late greeting and the additional triage run.
        self.assertEqual(refreshed["counts"]["edges"]["e_in_flt"], len(expected) + 2)
        light_history = feed(include_counts=0)
        self.assertNotIn("counts", light_history)
        self.assertEqual(light_history["items"], refreshed["items"])

    def test_explicit_handoff_shows_its_unconfirmed_ack_without_assigning_it_to_followup(self) -> None:
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "issue", "content": "借阅记录有误"},
            classify_message("text", "借阅记录有误"),
        )
        first = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "ask-staff", "content": "人工"},
            classify_message("text", "人工"),
        )
        followup = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "add-detail", "content": "借阅记录还是有误"},
            classify_message("text", "借阅记录还是有误"),
        )
        outcome = self.store.flush_batch(followup.batch.batch_id)
        self.assertEqual(outcome.staff_case_id, first.staff_case_id)
        self.store.record_outbound_reply(
            account_id="gh_acc", reader_id="o_reader", trigger_kind="fallback_staff",
            trigger_ref_id=first.staff_case_id, content="已转人工", delivery_mode="direct_https", status="unknown",
        )
        flights = build_flow_feed_payload(self.store.list_flow_events())["items"]
        by_seq = {item["seq"]: item for item in flights}
        self.assertEqual(by_seq[first.seq]["gate_id"], "gate_staff")
        self.assertEqual(by_seq[first.seq]["outbound_label"], "发送结果未确认")
        self.assertEqual(by_seq[followup.seq]["gate_id"], "gate_staff")
        self.assertEqual(by_seq[followup.seq]["outbound_status"], "")

    def test_flow_uses_linked_outbound_status_for_the_current_triage_run(self) -> None:
        event = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "outbox-1", "content": "怎样预约研讨室"},
            FilterDecision(category="question", reason="valid_text", normalized_text="怎样预约研讨室"),
        )
        assert event.batch is not None
        batch_id = event.batch.batch_id
        self.store.flush_batch(batch_id)
        self.store.record_triage_run(
            batch_id=batch_id, account_id="gh_acc", reader_id="o_reader", generation=1,
            clarified_already=False, stage_path="tier2_short", reply_preview="可在线预约",
            outbound=("tier2_short", batch_id, event.seq),
        )
        # A legacy row sharing the trigger must not replace this run's own delivery status.
        self.store.record_outbound_reply(
            account_id="gh_acc", reader_id="o_reader", trigger_kind="tier2_short", trigger_ref_id=batch_id,
            content="旧回复", delivery_mode="direct_https", status="sent",
        )

        initial = build_flow_feed_payload(self.store.list_flow_events())["items"][0]
        self.assertEqual(initial["outbound_status"], "pending")
        self.assertEqual(initial["outbound_label"], "待发送")
        self.assertEqual(initial["reply_text"], "可在线预约")

    def test_standalone_flow_tab_accessible_to_both_librarian_and_admin(self) -> None:
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "oSecretReader42", "msg_type": "text", "msg_id": "m-g1", "content": "你好"},
            FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
        )
        # Create a restricted user WITHOUT view_workbench permission
        self.store.create_dashboard_user(
            username="preset_only",
            display_name="仅草稿员",
            password="preset-only-pw",
            role="librarian",
            permissions=(PERM_DRAFT_PRESET,),
        )
        restricted_hdr = {"authorization": _basic_auth("preset_only", "preset-only-pw")}

        # Unauthenticated -> 401; lacking view_workbench -> 403
        self.assertEqual(self.client.request("GET", FLOW_PAGE_PATH).status_code, 401)
        self.assertEqual(self.client.request("GET", FLOW_FEED_PATH).status_code, 401)
        self.assertEqual(self.client.request("GET", FLOW_PAGE_PATH, headers=restricted_hdr).status_code, 403)
        self.assertEqual(self.client.request("GET", FLOW_FEED_PATH, headers=restricted_hdr).status_code, 403)

        # Both Admin AND Librarian can open /dashboard/flow and poll /dashboard/flow/feed
        for role_hdr in (self.admin_hdr, self.lib_hdr):
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=role_hdr)
            self.assertEqual(page.status_code, 200)
            self.assertIn("flow-radar-panel", page.text)
            self.assertIn("实时消息分流航图", page.text)
            self.assertIn(f'href="{FLOW_PAGE_PATH}" aria-current="page"', page.text)
            self.assertIn("flow-speed-group", page.text)
            self.assertIn(f"'sha256-{FLOW_SCRIPT_SHA256}'", page.headers.get("content-security-policy", ""))
            self.assertIn(FLOW_SCRIPT, page.text)
            self.assertNotIn("oSecretReader42", page.text)

            feed = self.client.request("GET", FLOW_FEED_PATH, headers=role_hdr)
            self.assertEqual(feed.status_code, 200)
            self.assertEqual(feed.headers.get("cache-control"), "no-store")
            self.assertNotIn("oSecretReader42", feed.text)
            body = json.loads(feed.text)
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["message_text"], "你好")

        # Sidebar link appears on both /dashboard/librarian and /dashboard/admin,
        # and /dashboard/admin no longer embeds the radar panel directly.
        lib_home = self.client.request("GET", "/dashboard/librarian", headers=self.lib_hdr)
        self.assertEqual(lib_home.status_code, 200)
        self.assertIn(f'href="{FLOW_PAGE_PATH}"', lib_home.text)

        admin_home = self.client.request("GET", "/dashboard/admin", headers=self.admin_hdr)
        self.assertEqual(admin_home.status_code, 200)
        self.assertIn(f'href="{FLOW_PAGE_PATH}"', admin_home.text)
        self.assertNotIn("flow-radar-panel", admin_home.text)

    def test_flow_events_outbound_collision_batch_vs_case_with_and_without_triage(self) -> None:
        # Scenario A: Reader A batch_id=1 (preset_exact, sent) collides with Reader B batch_id=2 / case_id=1
        # (decision_staff + fallback_staff, shadow), WITH triage_runs.
        a_res = self.store.ingest_event(
            {"to_user": "gh_x", "from_user": "o_reader_a", "msg_type": "text", "msg_id": "c-a1", "content": "图书续借"},
            FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
        )
        assert a_res.batch is not None and a_res.batch.batch_id == 1
        self.store.record_triage_run(
            batch_id=1,
            account_id="gh_x",
            reader_id="o_reader_a",
            generation=1,
            clarified_already=False,
            stage_path="exact_alias",
            preset_id="renew",
            reply_preview="图书续借方法：登录读者证在线办理。",
        )
        self.store.record_outbound_reply(
            account_id="gh_x",
            reader_id="o_reader_a",
            trigger_kind="preset_exact",
            trigger_ref_id=1,
            content="图书续借方法：登录读者证在线办理。",
            delivery_mode="direct_https",
            status="sent",
        )

        b_res = self.store.ingest_event(
            {"to_user": "gh_x", "from_user": "o_reader_b", "msg_type": "text", "msg_id": "c-b1", "content": "我的账号扣费异常"},
            FilterDecision(category="question", reason="valid_text", normalized_text="我的账号扣费异常"),
        )
        assert b_res.batch is not None and b_res.batch.batch_id == 2
        case1 = self.store.create_staff_case(
            account_id="gh_x",
            reader_id="o_reader_b",
            summary="账号扣费异常",
            latest_message="我的账号扣费异常",
            source_batch_id=2,
            source_event_seq=b_res.seq,
        )
        self.assertEqual(case1.case_id, 1)
        self.store.record_triage_run(
            batch_id=2,
            account_id="gh_x",
            reader_id="o_reader_b",
            generation=1,
            clarified_already=False,
            stage_path="decision_staff",
            decision_route="staff_action",
            reply_preview="已为您转交人工馆员核查扣费记录。",
            staff_case_id=1,
        )
        self.store.record_outbound_reply(
            account_id="gh_x",
            reader_id="o_reader_b",
            trigger_kind="fallback_staff",
            trigger_ref_id=1,
            content="已为您转交人工馆员核查扣费记录。",
            delivery_mode="shadow",
            status="shadow",
        )

        # Scenario B: Same collision WITHOUT triage_runs (simulating _escalate_failed_batch) across two readers
        # AND for the same reader so neither cross-reader nor same-reader batch/case IDs can cross-contaminate.
        with tempfile.TemporaryDirectory() as tmp2:
            store2 = SupportStore(Path(tmp2) / "flow_escalate.sqlite")
            try:
                ra = store2.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_ra_priv", "msg_type": "text", "msg_id": "e-a1", "content": "图书续借"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
                )
                assert ra.batch is not None and ra.batch.batch_id == 1
                store2.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_ra_priv",
                    trigger_kind="preset_exact",
                    trigger_ref_id=1,
                    content="读者A的续借回复内容",
                    delivery_mode="direct_https",
                    status="sent",
                )
                rb = store2.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_rb_priv", "msg_type": "text", "msg_id": "e-b1", "content": "扣费失败"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="扣费失败"),
                )
                assert rb.batch is not None and rb.batch.batch_id == 2
                c1 = store2.create_staff_case(
                    account_id="gh_x",
                    reader_id="o_rb_priv",
                    summary="扣费失败",
                    latest_message="扣费失败",
                    source_batch_id=2,
                    source_event_seq=rb.seq,
                )
                self.assertEqual(c1.case_id, 1)
                store2.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_rb_priv",
                    trigger_kind="fallback_tier2_error",
                    trigger_ref_id=1,
                    content="读者B的异常兜底提示",
                    delivery_mode="direct_https",
                    status="failed",
                )
                out2 = store2.list_flow_events(limit=20)
                serialized2 = json.dumps(out2, ensure_ascii=False)
                self.assertNotIn("gh_x", serialized2)
                self.assertNotIn("o_ra_priv", serialized2)
                self.assertNotIn("o_rb_priv", serialized2)
                by_seq2 = {it["seq"]: it for it in out2["items"]}
                self.assertEqual(by_seq2[ra.seq]["outbound_status"], "sent")
                self.assertEqual(by_seq2[ra.seq]["reply_text"], "读者A的续借回复内容")
                self.assertEqual(by_seq2[rb.seq]["outbound_status"], "failed")
                self.assertEqual(by_seq2[rb.seq]["reply_text"], "读者B的异常兜底提示")
            finally:
                store2.close()

        # Scenario C: Same reader owns both batch_id=1 (preset_exact, sent) and batch_id=2 / case_id=1
        # (escalated without triage_runs, fallback_tier2_error, shadow) -> namespace split keeps them distinct.
        with tempfile.TemporaryDirectory() as tmp3:
            store3 = SupportStore(Path(tmp3) / "flow_same_reader.sqlite", merge_enabled=True)
            try:
                m1 = store3.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_same", "msg_type": "text", "msg_id": "sr1", "content": "图书续借"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
                )
                assert m1.batch is not None and m1.batch.batch_id == 1
                store3.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_same",
                    trigger_kind="preset_exact",
                    trigger_ref_id=1,
                    content="同读者续借模板",
                    delivery_mode="direct_https",
                    status="sent",
                )
                store3.flush_batch(1)
                m2 = store3.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_same", "msg_type": "text", "msg_id": "sr2", "content": "扣费异常"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="扣费异常"),
                )
                assert m2.batch is not None and m2.batch.batch_id == 2
                sc1 = store3.create_staff_case(
                    account_id="gh_x",
                    reader_id="o_same",
                    summary="扣费异常",
                    latest_message="扣费异常",
                    source_batch_id=2,
                    source_event_seq=m2.seq,
                )
                self.assertEqual(sc1.case_id, 1)
                store3.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_same",
                    trigger_kind="fallback_tier2_error",
                    trigger_ref_id=1,
                    content="同读者异常兜底提示",
                    delivery_mode="shadow",
                    status="shadow",
                )
                by_seq3 = {it["seq"]: it for it in store3.list_flow_events(limit=20)["items"]}
                self.assertEqual(by_seq3[m1.seq]["outbound_status"], "sent")
                self.assertEqual(by_seq3[m1.seq]["reply_text"], "同读者续借模板")
                self.assertEqual(by_seq3[m2.seq]["outbound_status"], "shadow")
                self.assertEqual(by_seq3[m2.seq]["reply_text"], "同读者异常兜底提示")
            finally:
                store3.close()

        out = self.store.list_flow_events(limit=20)
        serialized = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("gh_x", serialized)
        self.assertNotIn("o_reader_a", serialized)
        self.assertNotIn("o_reader_b", serialized)
        by_seq = {it["seq"]: it for it in out["items"]}
        self.assertEqual(by_seq[a_res.seq]["outbound_status"], "sent")
        self.assertEqual(by_seq[a_res.seq]["outbound_mode"], "direct_https")
        self.assertEqual(by_seq[b_res.seq]["outbound_status"], "shadow")
        self.assertEqual(by_seq[b_res.seq]["outbound_mode"], "shadow")
        self.assertEqual(by_seq[b_res.seq]["reply_text"], "已为您转交人工馆员核查扣费记录。")

    def test_flow_events_outbound_collision_seq1_greeting_vs_batch1_unknown_and_decision_greeting(self) -> None:
        fixed_t = 1764720000.0
        # Case 1: seq=1 filter greeting ('sent') vs seq=2 batch_id=1 fallback_unknown ('shadow'),
        # even under identical timestamps and both before and after triage_runs.
        with tempfile.TemporaryDirectory() as tmp1:
            s1 = SupportStore(Path(tmp1) / "g_unknown.sqlite", clock=lambda: fixed_t)
            try:
                g1 = s1.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "g1", "content": "你好"},
                    FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
                )
                self.assertEqual(g1.seq, 1)
                s1.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="欢迎来到图书馆！",
                    delivery_mode="direct_https",
                    status="sent",
                )
                q1 = s1.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "q1", "content": "火星门票多少钱"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="火星门票多少钱"),
                )
                assert q1.batch is not None and q1.batch.batch_id == 1

                # While q1 is still in-flight (no outbound reply yet), it MUST NOT steal seq=1's filter greeting!
                inflight = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(inflight[g1.seq]["outbound_status"], "sent")
                self.assertEqual(inflight[q1.seq]["outbound_status"], "")
                self.assertEqual(inflight[q1.seq]["reply_text"], "")

                # Once batch_id=1 writes fallback_unknown ('shadow'), even before triage_runs it matches fallback_unknown.
                s1.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="fallback_unknown",
                    trigger_ref_id=1,
                    content="该问题暂不在本馆服务范围内。",
                    delivery_mode="shadow",
                    status="shadow",
                )
                before_triage = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(before_triage[g1.seq]["outbound_status"], "sent")
                self.assertEqual(before_triage[g1.seq]["reply_text"], "欢迎来到图书馆！")
                self.assertEqual(before_triage[q1.seq]["outbound_status"], "shadow")
                self.assertEqual(before_triage[q1.seq]["reply_text"], "该问题暂不在本馆服务范围内。")

                s1.record_triage_run(
                    batch_id=1,
                    account_id="gh_g",
                    reader_id="o_same_user",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_unknown_fallback",
                    decision_route="unknown",
                    reply_preview="该问题暂不在本馆服务范围内。",
                )
                after_triage = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(after_triage[g1.seq]["outbound_status"], "sent")
                self.assertEqual(after_triage[q1.seq]["outbound_status"], "shadow")
            finally:
                s1.close()

        # Case 2: seq=1 filter greeting ('sent') vs seq=2 batch_id=1 decision_greeting ('shadow') for the SAME
        # reader under identical timestamps -> both ('greeting', 1) rows coexist without overwriting each other.
        with tempfile.TemporaryDirectory() as tmp2:
            s2 = SupportStore(Path(tmp2) / "g_decision.sqlite", clock=lambda: fixed_t)
            try:
                g1 = s2.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "gd1", "content": "你好"},
                    FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
                )
                self.assertEqual(g1.seq, 1)
                s2.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="前置过滤问候回复",
                    delivery_mode="direct_https",
                    status="sent",
                )
                q1 = s2.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "gd2", "content": "哈喽呀同学"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="哈喽呀同学"),
                )
                assert q1.batch is not None and q1.batch.batch_id == 1
                s2.record_triage_run(
                    batch_id=1,
                    account_id="gh_g",
                    reader_id="o_same_user",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_greeting",
                    decision_route="greeting",
                    reply_preview="决策问候回复",
                )
                s2.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="决策问候回复",
                    delivery_mode="shadow",
                    status="shadow",
                )
                rows = {it["seq"]: it for it in s2.list_flow_events(limit=20)["items"]}
                self.assertEqual(rows[g1.seq]["outbound_status"], "sent")
                self.assertEqual(rows[g1.seq]["reply_text"], "前置过滤问候回复")
                self.assertEqual(rows[q1.seq]["outbound_status"], "shadow")
                self.assertEqual(rows[q1.seq]["reply_text"], "决策问候回复")
            finally:
                s2.close()

    def test_flow_events_failed_batch_reply_escalated_to_staff_case_keeps_failed_status_even_after_reopen(self) -> None:
        now_t = [1764721000.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "failed_escalate.sqlite", merge_enabled=True, clock=lambda: now_t[0])
            try:
                # 1) Failed tier2_short reply escalated via _escalate_failed_outbound (create_staff_case)
                q_rag = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe1", "content": "研讨室预约流程"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="研讨室预约流程"),
                )
                assert q_rag.batch is not None
                store.flush_batch(q_rag.batch.batch_id)
                store.record_triage_run(
                    batch_id=q_rag.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_short",
                    decision_route="public_qa",
                    reply_preview="请在微信公众号菜单点击研讨室预约。",
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    trigger_kind="tier2_short",
                    trigger_ref_id=q_rag.batch.batch_id,
                    content="请在微信公众号菜单点击研讨室预约。",
                    delivery_mode="direct_https",
                    status="failed",
                    errcode=45015,
                    errmsg="response time out",
                )
                esc_case = store.create_staff_case(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    summary="[自动回复送达失败:errcode_45015] 研讨室预约流程",
                    latest_message="研讨室预约流程",
                    source_batch_id=q_rag.batch.batch_id,
                    source_event_seq=q_rag.seq,
                    case_kind="staff_todo",
                )

                # 2) Failed exact_alias/preset_exact reply also escalated via create_staff_case
                q_pre = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_pre_reader", "msg_type": "text", "msg_id": "fe2", "content": "开馆时间"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="开馆时间"),
                )
                assert q_pre.batch is not None
                store.flush_batch(q_pre.batch.batch_id)
                store.record_triage_run(
                    batch_id=q_pre.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="exact_alias",
                    preset_id="hours",
                    reply_preview="每日 08:00-22:30 开放。",
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    trigger_kind="preset_exact",
                    trigger_ref_id=q_pre.batch.batch_id,
                    content="每日 08:00-22:30 开放。",
                    delivery_mode="direct_https",
                    status="failed",
                )
                store.create_staff_case(
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    summary="[自动回复送达失败:rejected] 开馆时间",
                    latest_message="开馆时间",
                    source_batch_id=q_pre.batch.batch_id,
                    source_event_seq=q_pre.seq,
                    case_kind="staff_todo",
                )

                # Before any follow-up: both escalated failed batch replies MUST keep outbound_status == 'failed'
                before = {it["seq"]: it for it in store.list_flow_events(limit=20)["items"]}
                self.assertEqual(before[q_rag.seq]["outbound_status"], "failed")
                self.assertEqual(before[q_rag.seq]["staff_case_id"], esc_case.case_id)
                self.assertEqual(before[q_pre.seq]["outbound_status"], "failed")

                # 3) Silent follow-up appended while esc_case is open -> MUST stay '' even after later reopen
                now_t[0] += 10.0
                q_silent = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe3", "content": "请问有人吗"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="请问有人吗"),
                )
                assert q_silent.batch is not None
                store.flush_batch(q_silent.batch.batch_id)
                store.append_followup_to_staff_case(
                    esc_case.case_id,
                    merged_text="请问有人吗",
                    source_batch_id=q_silent.batch.batch_id,
                    source_event_seq=q_silent.seq,
                )
                store.record_triage_run(
                    batch_id=q_silent.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_case_followup",
                    decision_route="staff_action",
                    reply_preview="",
                    staff_case_id=esc_case.case_id,
                )

                # 4) Staff replies, then reader reopens esc_case triggering staff_case_reopened ('sent')
                now_t[0] += 10.0
                store.mark_staff_case_replied(esc_case.case_id, reply_content="已人工回复", operator_username="admin")
                now_t[0] += 10.0
                q_reopen = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe4", "content": "还是预约不了"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="还是预约不了"),
                )
                assert q_reopen.batch is not None
                store.flush_batch(q_reopen.batch.batch_id)
                store.append_followup_to_staff_case(
                    esc_case.case_id,
                    merged_text="还是预约不了",
                    source_batch_id=q_reopen.batch.batch_id,
                    source_event_seq=q_reopen.seq,
                )
                store.record_triage_run(
                    batch_id=q_reopen.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_case_followup",
                    decision_route="staff_action",
                    reply_preview="您的补充已记录并转交馆员继续跟进。",
                    staff_case_id=esc_case.case_id,
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    trigger_kind="staff_case_reopened",
                    trigger_ref_id=esc_case.case_id,
                    content="您的补充已记录并转交馆员继续跟进。",
                    delivery_mode="direct_https",
                    status="sent",
                )

                after = {it["seq"]: it for it in store.list_flow_events(limit=20)["items"]}
                self.assertEqual(after[q_rag.seq]["outbound_status"], "failed")
                self.assertEqual(after[q_pre.seq]["outbound_status"], "failed")
                self.assertEqual(after[q_silent.seq]["outbound_status"], "")
                self.assertEqual(after[q_reopen.seq]["outbound_status"], "sent")
            finally:
                store.close()

    def test_gray_enroll_secret_keyword_masked_in_flow_store_page_and_feed(self) -> None:
        secret_kw = "STU_BETA_2026"
        decision = classify_message("text", secret_kw, gray_enroll_keyword=secret_kw)
        self.assertEqual(decision.category, "gray_enroll")
        ev = self.store.ingest_event(
            {
                "to_user": "gh_acc",
                "from_user": "o_secret_gray_tester_1",
                "msg_type": "text",
                "msg_id": "m-gray-1",
                "content": secret_kw,
            },
            decision,
        )
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id="o_secret_gray_tester_1",
            trigger_kind="gray_enroll",
            trigger_ref_id=ev.seq,
            content=GRAY_ENROLL_ADDED_REPLY,
            delivery_mode="direct_https",
            status="sent",
        )

        raw_with_content = self.store.list_flow_events(limit=20, include_content=True)
        self.assertNotIn(secret_kw, json.dumps(raw_with_content, ensure_ascii=False))
        self.assertEqual(len(raw_with_content["items"]), 1)
        raw_item = raw_with_content["items"][0]
        self.assertEqual(raw_item["filter_category"], "gray_enroll")
        self.assertEqual(raw_item["message_text"], "灰度名单口令消息，内容不展示")
        self.assertEqual(raw_item["excerpt"], "灰度名单口令消息，内容不展示")
        self.assertEqual(raw_item["reply_text"], GRAY_ENROLL_ADDED_REPLY)

        raw_without_content = self.store.list_flow_events(limit=20, include_content=False)
        self.assertNotIn(secret_kw, json.dumps(raw_without_content, ensure_ascii=False))
        self.assertEqual(raw_without_content["items"][0]["message_text"], "")
        self.assertEqual(raw_without_content["items"][0]["excerpt"], "")

        for role_hdr in (self.lib_hdr, self.admin_hdr):
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=role_hdr)
            self.assertEqual(page.status_code, 200)
            self.assertIn("灰度名单口令消息，内容不展示", page.text)
            self.assertNotIn(secret_kw, page.text)

            feed = self.client.request("GET", FLOW_FEED_PATH, headers=role_hdr)
            self.assertEqual(feed.status_code, 200)
            self.assertNotIn(secret_kw, feed.text)
            body = json.loads(feed.text)
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["filter_category"], "gray_enroll")
            self.assertEqual(body["items"][0]["message_text"], "灰度名单口令消息，内容不展示")
            self.assertEqual(body["items"][0]["excerpt"], "灰度名单口令消息，内容不展示")


if __name__ == "__main__":
    unittest.main()
