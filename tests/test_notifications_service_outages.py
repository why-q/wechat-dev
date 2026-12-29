from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from support_backend import SupportStore
from support_backend.notifications import NOTIFICATION_SCRIPT

if __package__:
    from tests._notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )
else:
    from _notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
        _basic_auth,
    )

class NotificationRouteAndCSPTestsServiceOutages(_NotificationRouteAndCSPTestsSupport):
    def test_service_down_notifications_skip_degraded_fallback_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # 1) Initial ok & degraded -> cursor init returns no items
                store.record_service_health_checks([
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "rag_llm_api", "status": "degraded", "summary": "slow"},
                ])
                init = store.poll_service_down_notifications(after_check_id=None)
                self.assertEqual(init["items"], [])
                cur = init["latest_check_id"]
                self.assertGreater(cur, 0)

                # 2) Degraded + down-with-fallback -> NO alert
                store.record_service_health_checks([
                    {"service_key": "wechat_api", "status": "degraded", "summary": "slow"},
                    {
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": "http_502",
                        "summary": "primary down",
                        "detail": {"has_fallback": True},
                    },
                ])
                r1 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(r1["items"], [])
                cur = r1["latest_check_id"]

                # 3) Truly down (no fallback) -> triggers 1 alert
                store.record_service_health_checks([
                    {
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": "http_503",
                        "summary": "cloud 503",
                    },
                ])
                r2 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(len(r2["items"]), 1)
                self.assertEqual(r2["items"][0]["service_key"], "cloud_hosting")
                self.assertEqual(r2["items"][0]["target_url"], "/dashboard/admin/monitor")
                cur = r2["latest_check_id"]

                # 4) Consecutive down for same service -> deduplicated (0 alerts)
                store.record_service_health_checks([
                    {
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": "http_503",
                        "summary": "still down",
                    },
                ])
                r3 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(r3["items"], [])
                cur = r3["latest_check_id"]

                # 5) Recovery (ok) then down again -> triggers new alert
                store.record_service_health_checks([
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "recovered"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "timeout", "summary": "down again"},
                ])
                r4 = store.poll_service_down_notifications(after_check_id=cur)
                self.assertEqual(len(r4["items"]), 1)
                self.assertEqual(r4["items"][0]["error_code"], "timeout")
                self.assertFalse(r4["has_more"])
            finally:
                store.close()

    def test_service_down_notifications_do_not_drop_after_many_suppressed_downs_and_paginate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # Baseline: services start healthy, except relay_pipeline starts already down
                store.record_service_health_checks([
                    {"service_key": "rag_llm_api", "status": "ok", "summary": "ok"},
                    {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "sqlite_store", "status": "ok", "summary": "ok"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "pre_down", "summary": "already down"},
                ])
                cur = store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

                # Insert >30 suppressed down checks (20 fallback-covered + 20 consecutive down = 40 suppressed)
                suppressed = []
                for idx in range(20):
                    suppressed.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": f"fb_{idx}",
                        "summary": "primary down with fallback",
                        "detail": {"has_fallback": True},
                    })
                    suppressed.append({
                        "service_key": "relay_pipeline",
                        "status": "down",
                        "error_code": f"dup_{idx}",
                        "summary": "still down",
                    })
                store.record_service_health_checks(suppressed)

                # Then a fresh critical no-fallback ok -> down transition occurs after all 40 suppressed rows
                store.record_service_health_checks([
                    {
                        "service_key": "wechat_api",
                        "status": "down",
                        "error_code": "wx_503",
                        "summary": "微信接口不可用",
                    },
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "healthy"},
                ])
                polled = store.poll_service_down_notifications(after_check_id=cur, limit=10)
                self.assertFalse(polled["has_more"])
                self.assertEqual([it["service_key"] for it in polled["items"]], ["wechat_api"])
                self.assertEqual(polled["items"][0]["error_code"], "wx_503")
                cur = polled["latest_check_id"]

                # Next poll sees no new alerts
                self.assertEqual(store.poll_service_down_notifications(after_check_id=cur)["items"], [])

                # Paginate five ongoing outages interleaved with suppressed downs, limit=2.
                burst = []
                service_keys = ("cloud_hosting", "sqlite_store", "decision_api", "rag_embedding_api", "rag_index")
                for round_i, service_key in enumerate(service_keys):
                    burst.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": "fb_noise",
                        "summary": "fallback noise",
                        "detail": {"has_fallback": True},
                    })
                    burst.append({
                        "service_key": service_key,
                        "status": "down",
                        "error_code": f"outage_{round_i}",
                        "summary": f"outage #{round_i}",
                    })
                    burst.append({
                        "service_key": service_key,
                        "status": "down",
                        "error_code": f"outage_{round_i}_dup",
                        "summary": "consecutive down",
                    })
                burst.append({"service_key": "wechat_api", "status": "ok", "summary": "trailing ok"})
                saved_burst = store.record_service_health_checks(burst)
                global_max = saved_burst[-1].check_id

                collected: list[str] = []
                page_cur = cur
                p1 = store.poll_service_down_notifications(after_check_id=page_cur, limit=2)
                self.assertTrue(p1["has_more"])
                self.assertEqual(len(p1["items"]), 2)
                self.assertEqual(p1["latest_check_id"], p1["items"][-1]["check_id"])
                self.assertLess(p1["latest_check_id"], global_max)
                collected.extend(it["error_code"] for it in p1["items"])

                p2 = store.poll_service_down_notifications(after_check_id=p1["latest_check_id"], limit=2)
                self.assertTrue(p2["has_more"])
                self.assertEqual(len(p2["items"]), 2)
                self.assertEqual(p2["latest_check_id"], p2["items"][-1]["check_id"])
                collected.extend(it["error_code"] for it in p2["items"])

                p3 = store.poll_service_down_notifications(after_check_id=p2["latest_check_id"], limit=2)
                self.assertFalse(p3["has_more"])
                self.assertEqual(len(p3["items"]), 1)
                self.assertEqual(p3["latest_check_id"], global_max)
                collected.extend(it["error_code"] for it in p3["items"])

                self.assertEqual(collected, [f"outage_{i}" for i in range(5)])
            finally:
                store.close()

    def test_monitor_poll_skips_outages_that_ended_before_delivery(self) -> None:
        rows = self.store.record_service_health_checks([
            {"service_key": "wechat_api", "status": "ok"},
            {"service_key": "wechat_api", "status": "down", "error_code": "timeout"},
            {"service_key": "decision_api", "status": "down", "error_code": "timeout"},
            {"service_key": "rag_llm_api", "status": "down", "error_code": "http_503"},
            {"service_key": "wechat_api", "status": "ok"},
            {"service_key": "decision_api", "status": "degraded"},
            {"service_key": "rag_llm_api", "status": "down", "detail": {"has_fallback": True}},
        ])
        response = self.client.request(
            "GET",
            f"/dashboard/notifications/poll?after_id=0&after_monitor_id={rows[0].check_id}",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.text)
        self.assertEqual(body["monitor_alerts"], [])
        self.assertEqual(body["monitor_latest_id"], rows[-1].check_id)
        self.assertFalse(body["monitor_has_more"])

    def test_monitor_cursor_endpoint_and_client_js_pagination_and_no_rewind(self) -> None:
        import shutil
        import subprocess

        # Verify HTTP endpoint exposes monitor_has_more alongside monitor_latest_id and monitor_alerts
        self.store.record_service_health_checks([
            {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
            {"service_key": "wechat_api", "status": "down", "error_code": "err_1", "summary": "down"},
        ])
        resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0&after_monitor_id=0",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.text)
        self.assertIn("monitor_has_more", body)
        self.assertFalse(body["monitor_has_more"])
        self.assertEqual(len(body["monitor_alerts"]), 1)

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT monitor cursor test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runMonScenario(initialMon, responses, onFetch) {
  const storage = { library_dashboard_notif_cursor_v1: '0' };
  if (initialMon !== null) storage['library_dashboard_monitor_cursor_v1'] = String(initialMon);
  const fetchedUrls = [];
  const nativeCalls = [];
  let idx = 0;
  let scheduled = null;
  function mkEl(attrs) {
    return {
      attributes: Object.assign({}, attrs || {}),
      children: [],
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
      addEventListener() {},
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild() {},
      querySelector() { return null; },
    };
  }
  const bar = mkEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl(),
    'dashboard-notif-label': mkEl(),
    'dashboard-notif-test': mkEl(),
    'dashboard-notif-toasts': mkEl(),
  };
  function FakeNotif(title, opts) { nativeCalls.push({ title, body: opts && opts.body, tag: opts && opts.tag }); }
  FakeNotif.permission = 'granted';
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/admin', pathname: '/dashboard/admin', hash: '' },
    addEventListener() {},
    focus() {},
  };
  global.document = {
    title: 'Admin',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl(); },
    createElement() { return mkEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { if (ms === 5000) scheduled = fn; return 1; };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    if (onFetch) onFetch(storage, idx);
    const payload = responses[idx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };
  eval(scriptSrc);
  return (async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
    while (idx < responses.length && scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      for (let i = 0; i < 10; i++) await Promise.resolve();
    }
    return { fetchedUrls, nativeCalls, finalMonCursor: storage['library_dashboard_monitor_cursor_v1'] };
  })();
}

(async () => {
  // 1) Paginated monitor_has_more=true advances only to last returned check_id, then catches next page
  const paged = await runMonScenario(10, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 20, monitor_has_more: true,
      monitor_alerts: [
        { check_id: 15, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: 'down 1' },
        { check_id: 20, service_key: 'cloud_hosting', service_name: '微信云托管转发服务', summary: 'down 2' },
      ],
    },
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 50, monitor_has_more: false,
      monitor_alerts: [
        { check_id: 35, service_key: 'sqlite_store', service_name: 'SQLite 存储', summary: 'down 3' },
      ],
    },
  ]);

  // 2) Multi-tab race: another tab advances monCursor to 100 while truncated page (latest=20, has_more=true) returns
  const multiTab = await runMonScenario(10, [
    {
      latest_id: 0, open_count: 0, emergency_count: 0, items: [],
      monitor_latest_id: 20, monitor_has_more: true,
      monitor_alerts: [
        { check_id: 15, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: 'old' },
      ],
    },
  ], (storage) => { storage['library_dashboard_monitor_cursor_v1'] = '100'; });

  // 3) DB reset (has_more=false, monitor_latest_id < effMon) still resets monCursor cleanly
  const reset = await runMonScenario(500, [
    { latest_id: 0, open_count: 0, emergency_count: 0, items: [], monitor_latest_id: 3, monitor_has_more: false, monitor_alerts: [] },
  ]);

  console.log(JSON.stringify({ paged, multiTab, reset }));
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
        self.assertEqual(
            out["paged"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0&after_monitor_id=10",
                "/dashboard/notifications/poll?after_id=0&after_monitor_id=20",
            ],
        )
        self.assertEqual(out["paged"]["finalMonCursor"], "50")
        self.assertEqual(len(out["paged"]["nativeCalls"]), 2)
        self.assertEqual(out["multiTab"]["finalMonCursor"], "100")
        self.assertEqual(out["multiTab"]["nativeCalls"], [])
        self.assertEqual(out["reset"]["finalMonCursor"], "3")

    def test_service_down_notifications_interleaved_streaks_and_bounded_prev_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # Seed baseline: relay_pipeline already down, cloud_hosting & wechat_api ok
                store.record_service_health_checks([
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "init_down", "summary": "down"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "ok"},
                    {"service_key": "wechat_api", "status": "ok", "summary": "ok"},
                ])
                cur = store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

                # Build >600 rows (>1 scan batch of 500) combining long consecutive down streaks,
                # fallback-covered downs, and interleaved ok -> down -> down -> ok -> down transitions.
                records = []
                for idx in range(300):
                    records.append({
                        "service_key": "relay_pipeline",
                        "status": "down",
                        "error_code": f"still_down_{idx}",
                        "summary": "still down",
                    })
                    records.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": f"fb_down_{idx}",
                        "summary": "down with fallback",
                        "detail": {"has_fallback": True},
                    })
                # Interleaved transitions across cloud_hosting and wechat_api
                records.extend([
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_1", "summary": "cloud down 1"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_1_dup", "summary": "dup"},
                    {"service_key": "wechat_api", "status": "degraded", "summary": "slow"},
                    {"service_key": "wechat_api", "status": "down", "error_code": "wx_1", "summary": "wx down 1"},
                    {"service_key": "cloud_hosting", "status": "ok", "summary": "recovered"},
                    {"service_key": "cloud_hosting", "status": "down", "error_code": "ch_2", "summary": "cloud down 2"},
                    {"service_key": "relay_pipeline", "status": "ok", "summary": "recovered"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "rp_2", "summary": "relay down 2"},
                    {"service_key": "relay_pipeline", "status": "down", "error_code": "rp_2_dup", "summary": "dup"},
                ])
                store.record_service_health_checks(records)

                prev_lookups: list[str] = []

                def _trace(sql: str) -> None:
                    if "WHERE service_key =" in sql and "check_id <" in sql:
                        prev_lookups.append(sql)

                store._conn.set_trace_callback(_trace)
                try:
                    res = store.poll_service_down_notifications(after_check_id=cur, limit=10)
                finally:
                    store._conn.set_trace_callback(None)

                self.assertFalse(res["has_more"])
                self.assertEqual(
                    [(it["service_key"], it["error_code"]) for it in res["items"]],
                    [
                        ("wechat_api", "wx_1"),
                        ("cloud_hosting", "ch_2"),
                        ("relay_pipeline", "rp_2"),
                    ],
                )
                # At most 1 prior-status seed query per distinct service_key seen first as 'down'
                # (relay_pipeline, rag_llm_api, cloud_hosting = 3; wechat_api saw 'degraded' first = 0)
                self.assertLessEqual(len(prev_lookups), 3)
            finally:
                store.close()

    def test_service_down_notifications_alert_when_fallback_removed_during_outage(self) -> None:
        # 1) Same-poll transition: down(has_fallback=True) -> down(no fallback) -> down(no fallback)
        self.store.record_service_health_checks([
            {"service_key": "rag_llm_api", "status": "ok", "summary": "ok"},
            {"service_key": "decision_api", "status": "ok", "summary": "ok"},
        ])
        cur = self.store.poll_service_down_notifications(after_check_id=None)["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "fb_covered",
                "summary": "primary down with fallback",
                "detail": {"has_fallback": True},
            },
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "uncovered_same_poll",
                "summary": "fallback removed",
            },
            {
                "service_key": "rag_llm_api",
                "status": "down",
                "error_code": "uncovered_same_poll_dup",
                "summary": "still uncovered",
            },
        ])
        same_poll = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in same_poll["items"]],
            [("rag_llm_api", "uncovered_same_poll")],
        )
        cur = same_poll["latest_check_id"]

        # 2) Cross-poll transition: poll #1 sees down(has_fallback=True), poll #2 sees down(no fallback),
        #    poll #3 sees consecutive down(no fallback) -> deduplicated.
        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "fb_covered_1",
                "summary": "primary down with fallback",
                "detail": {"has_fallback": True},
            },
        ])
        r1 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r1["items"], [])
        cur = r1["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_cross_poll",
                "summary": "fallback disabled during outage",
            },
        ])
        r2 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in r2["items"]],
            [("decision_api", "uncovered_cross_poll")],
        )
        cur = r2["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_cross_poll_dup",
                "summary": "still down without fallback",
            },
        ])
        r3 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r3["items"], [])
        cur = r3["latest_check_id"]

        # 3) Fallback re-enabled then removed again during ongoing outage -> alerts on new uncovered transition
        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "fb_restored",
                "summary": "fallback re-enabled",
                "detail": {"has_fallback": True},
            },
        ])
        r4 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(r4["items"], [])
        cur = r4["latest_check_id"]

        self.store.record_service_health_checks([
            {
                "service_key": "decision_api",
                "status": "down",
                "error_code": "uncovered_again",
                "summary": "fallback removed again",
            },
        ])
        r5 = self.store.poll_service_down_notifications(after_check_id=cur)
        self.assertEqual(
            [(it["service_key"], it["error_code"]) for it in r5["items"]],
            [("decision_api", "uncovered_again")],
        )

if __name__ == "__main__":
    unittest.main()
