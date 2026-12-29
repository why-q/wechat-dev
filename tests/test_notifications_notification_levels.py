from __future__ import annotations

import json
import unittest
from support_backend.notifications import NOTIFICATION_SCRIPT, should_notify_for_level

if __package__:
    from tests._notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
    )
else:
    from _notifications_fixtures import (
        _NotificationRouteAndCSPTestsSupport,
    )

class NotificationRouteAndCSPTestsNotificationLevels(_NotificationRouteAndCSPTestsSupport):
    def test_l3_silences_announcements_and_staff_feedback_without_hiding_unread(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT level tests")
        harness = r"""
const vm = require('node:vm');
const script = require('node:fs').readFileSync(0, 'utf8');
const levelKey = 'library_dashboard_notif_level_v1';
const flush = () => new Promise(resolve => setImmediate(resolve));
const element = () => ({
  children: [], getAttribute() { return null; }, setAttribute() {}, addEventListener() {},
  appendChild(child) { this.children.push(child); },
});

async function poll(level, admin) {
  const storage = new Map([
    [levelKey, level],
    ['library_dashboard_notif_announcement_cursor_v1', '1'],
    ['library_dashboard_staff_fb_cursor_v1', '1'],
  ]);
  const bar = element(), toasts = element(), badge = element();
  const notifications = [], unread = [];
  const payload = admin ? {
    announcement_latest_seq: 2, announcement_unread_count: 1, announcement_total_count: 2,
    announcement_items: [{ announcement_id: 2, publish_seq: 2, title: '合成公告', is_pinned: true }],
    staff_feedback_latest_id: 2, staff_feedback_open_count: 2,
    staff_feedback_items: [{ feedback_id: 2, category: 'bug', title: '合成反馈' }],
  } : { staff_feedback_revision: 2, staff_feedback_unread_reply_count: 3 };
  const Notification = function(title, opts) { notifications.push(opts.tag); };
  Notification.permission = 'granted';
  let nextPoll;
  vm.runInNewContext(script, {
    window: {
      Notification,
      localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v) },
      addEventListener() {},
      dispatchEvent(ev) { if (ev.type === 'dashboard:announcement-state') unread.push(ev.detail); },
    },
    document: {
      getElementById: id => ({ 'dashboard-notif-bar': bar, 'dashboard-notif-toasts': toasts })[id],
      querySelector: sel => sel === '[data-notif-staff-feedback-badge]' ? badge : null,
      addEventListener() {}, createElement: element,
    },
    fetch: async () => ({ ok: true, json: async () => payload }),
    setTimeout(fn, delay) { if (delay === 5000) nextPoll = fn; },
    clearTimeout() {},
    CustomEvent: function(type, opts) { this.type = type; this.detail = opts?.detail; },
  });
  await flush();
  storage.set(levelKey, '2');
  nextPoll();
  await flush();
  return { notifications, unread, badge: badge.textContent, toasts: toasts.children.length };
}

(async () => {
  const results = {};
  for (const level of ['1', '2', '3']) {
    results[level] = [await poll(level, true), await poll(level, false)];
  }
  console.log(JSON.stringify(results));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness], input=NOTIFICATION_SCRIPT, text=True,
            capture_output=True, check=True, timeout=10,
        )
        for level, (admin, staff) in json.loads(proc.stdout).items():
            with self.subTest(level=level):
                enabled = level != "3"
                for kind in ("announcement", "staff_feedback"):
                    self.assertEqual(should_notify_for_level(level=level, item_kind=kind), enabled)
                self.assertEqual(admin["notifications"], ["library-announcement-2-2", "library-staff-fb-2"] if enabled else [])
                self.assertEqual(staff["notifications"], ["library_feedback_update_null"] if enabled else [])
                self.assertEqual((admin["toasts"], staff["toasts"]), (2, 1) if enabled else (0, 0))
                self.assertEqual((admin["badge"], staff["badge"]), ("2", "3"))
                self.assertEqual([state["unreadCount"] for state in admin["unread"]], [1, 1])
                self.assertEqual([state["hasNew"] for state in admin["unread"]], [True, False])

    def test_notification_client_js_levels_filtering_dedup_and_switching(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT level tests")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runLevelScenario(initialStorage, responses, opts) {
  const storage = Object.assign({}, initialStorage || {});
  const fetchedUrls = [];
  const nativeCalls = [];
  const nativeNotifications = [];
  const toastCards = [];
  let newMsgEvents = 0;
  let storageHandler = null;
  let respIdx = 0;
  let scheduled = null;

  function mkEl(attrs) {
    const listeners = {};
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
      addEventListener(ev, fn) { listeners[ev] = fn; },
      click() { if (listeners.click) listeners.click({ preventDefault() {} }); },
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const lvBtn1 = mkEl({ 'data-notif-level': '1', 'aria-pressed': 'false' });
  const lvBtn2 = mkEl({ 'data-notif-level': '2', 'aria-pressed': 'true' });
  const lvBtn3 = mkEl({ 'data-notif-level': '3', 'aria-pressed': 'false' });
  const levelsBox = mkEl();
  levelsBox.querySelectorAll = (sel) => (sel === '[data-notif-level]' ? [lvBtn1, lvBtn2, lvBtn3] : []);

  const toasts = mkEl();
  const origAppend = toasts.appendChild.bind(toasts);
  toasts.appendChild = (card) => {
    toastCards.push(card);
    return origAppend(card);
  };

  const bar = mkEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
    'data-level': '2',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl(),
    'dashboard-notif-label': mkEl(),
    'dashboard-notif-test': mkEl(),
    'dashboard-notif-levels': levelsBox,
    'dashboard-notif-toasts': toasts,
  };

  function FakeNotif(title, nOpts) {
    nativeCalls.push({ ...nOpts, title });
    nativeNotifications.push(this);
  }
  FakeNotif.permission = 'granted';
  FakeNotif.requestPermission = () => Promise.resolve('granted');

  global.CustomEvent = function(type) { this.type = type; };
  global.window = {
    Notification: FakeNotif,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: { href: 'https://dashboard.example/dashboard/admin', pathname: '/dashboard/admin', hash: '' },
    addEventListener(ev, fn) { if (ev === 'storage') storageHandler = fn; },
    dispatchEvent(ev) { if (ev && ev.type === 'dashboard:new-messages') newMsgEvents++; },
    focus() {},
  };
  global.document = {
    title: 'Dashboard',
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
    if (opts && opts.onFetch) opts.onFetch(storage, respIdx);
    const payload = responses[respIdx++];
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(payload) });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }
  async function tick() {
    if (scheduled) {
      const fn = scheduled;
      scheduled = null;
      fn();
      await flush();
    }
  }

  return (async () => {
    await flush();
    if (opts && opts.scripted) {
      await opts.scripted({ lvBtn1, lvBtn2, lvBtn3, tick, flush, storage, triggerStorage: (e) => storageHandler && storageHandler(e) });
    } else {
      while (respIdx < responses.length && scheduled) {
        await tick();
      }
    }
    return {
      fetchedUrls,
      nativeCalls,
      clickNavUrls: nativeNotifications.map((notification) => {
        notification.onclick();
        return window.location.href;
      }),
      toastBodies: toastCards.filter((card) => card.children.some((el) => el.className === 'notif-toast-foot'))
        .map((card) => card.children.find((el) => el.className === 'notif-toast-body')?.textContent),
      toastCount: toastCards.length,
      newMsgEvents,
      barLevel: bar.getAttribute('data-level'),
      pressed: [lvBtn1.getAttribute('aria-pressed'), lvBtn2.getAttribute('aria-pressed'), lvBtn3.getAttribute('aria-pressed')],
      storage: Object.assign({}, storage),
    };
  })();
}

(async () => {
  // 1) Level 1: notifies ordinary inbound message, deduplicates same-poll manual fallback case, paginates inbound
  const level1 = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 50, event_seq: 101, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: '静音舱报错' },
        ],
        inbound_latest_id: 102, inbound_has_more: true,
        inbound_items: [
          { seq: 101, staff_case_id: 50, reason_code: 'inbound', reason_label: '新私信', message_preview: '静音舱报错' },
          { seq: 102, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: '几点开馆' },
        ],
      },
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [],
        inbound_latest_id: 103, inbound_has_more: false,
        inbound_items: [
          { seq: 103, staff_case_id: null, reason_code: 'media', reason_label: '图片消息', message_preview: '[图片消息]' },
        ],
      },
    ],
  );

  // 2) Level 2 (default): does NOT send after_inbound_id, ignores ordinary inbound, notifies manual reply
  const level2 = await runLevelScenario(
    { library_dashboard_notif_cursor_v1: '10' },
    [
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 60, reason_code: 'staff_action', reason_label: '需人工跟进', message_preview: '查借阅记录' },
        ],
        inbound_latest_id: 250, inbound_has_more: false, inbound_items: [],
      },
    ],
  );

  // 3) Level 3: suppresses non-emergency manual replies, notifies ONLY emergency + monitor_alerts
  const level3 = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '3',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_monitor_cursor_v1: '5',
    },
    [
      {
        latest_id: 12, open_count: 2, emergency_count: 0,
        items: [
          { notification_id: 11, case_id: 70, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: '普通兜底' },
          { notification_id: 12, case_id: 71, reason_code: 'followup', reason_label: '读者追问', message_preview: '普通追问' },
        ],
        monitor_latest_id: 5, monitor_has_more: false, monitor_alerts: [],
        inbound_latest_id: 300, inbound_has_more: false, inbound_items: [],
      },
      {
        latest_id: 13, open_count: 3, emergency_count: 1,
        items: [
          { notification_id: 13, case_id: 72, reason_code: 'emergency', reason_label: '紧急事项', message_preview: '停电求助' },
        ],
        monitor_latest_id: 6, monitor_has_more: false,
        monitor_alerts: [
          { check_id: 6, service_key: 'wechat_api', service_name: '微信公众平台 API', summary: '超时' },
        ],
        inbound_latest_id: 301, inbound_has_more: false, inbound_items: [],
      },
    ],
  );

  // 4) Runtime switching: L2 -> L1 re-anchors inbound cursor cleanly without historical flood;
  //    then L3 -> L2 absorbs L3-era non-emergency item silently and alerts only after switch.
  const switching = await runLevelScenario(
    { library_dashboard_notif_cursor_v1: '10', library_dashboard_notif_inbound_cursor_v1: '50' },
    [
      // Initial poll on L2
      { latest_id: 10, open_count: 0, emergency_count: 0, items: [], inbound_latest_id: 50, inbound_has_more: false, inbound_items: [] },
      // Immediate sync poll after clicking L1 (no after_inbound_id -> anchors at 200 with zero flood!)
      { latest_id: 10, open_count: 0, emergency_count: 0, items: [], inbound_latest_id: 200, inbound_has_more: false, inbound_items: [] },
      // Next poll on L1 catches seq=201
      {
        latest_id: 10, open_count: 0, emergency_count: 0, items: [],
        inbound_latest_id: 201, inbound_has_more: false,
        inbound_items: [{ seq: 201, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: '切换后新消息' }],
      },
      // Sync poll after L3 -> L2 absorbs non-emergency id=11 silently
      {
        latest_id: 11, open_count: 1, emergency_count: 0,
        items: [{ notification_id: 11, case_id: 80, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'L3期间旧兜底' }],
        inbound_latest_id: 202, inbound_has_more: false, inbound_items: [],
      },
      // Subsequent poll on L2 alerts on new id=12
      {
        latest_id: 12, open_count: 2, emergency_count: 0,
        items: [{ notification_id: 12, case_id: 81, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'L2切回后新工单' }],
        inbound_latest_id: 203, inbound_has_more: false, inbound_items: [],
      },
    ],
    {
      scripted: async ({ lvBtn1, lvBtn2, lvBtn3, tick, flush, storage, triggerStorage }) => {
        lvBtn1.click();
        await flush(); // runs sync poll #2 (bootstrap inbound cursor to 200)
        await tick();  // runs poll #3 (catches seq 201)
        lvBtn3.click();
        await flush();
        lvBtn2.click();
        await flush(); // runs sync poll #4 (absorbs L3-era item 11)
        await tick();  // runs poll #5 (alerts on item 12)
        // Cross-tab storage sync to level 3
        storage['library_dashboard_notif_level_v1'] = '3';
        triggerStorage({ key: 'library_dashboard_notif_level_v1' });
      },
    },
  );

  // 5) Multi-tab no-rewind on truncated inbound page
  const inbMultiTab = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 10, open_count: 0, emergency_count: 0, items: [],
        inbound_latest_id: 120, inbound_has_more: true,
        inbound_items: [{ seq: 105, staff_case_id: null, reason_code: 'inbound', reason_label: '新私信', message_preview: 'old' }],
      },
    ],
    {
      onFetch: (storage) => { storage['library_dashboard_notif_inbound_cursor_v1'] = '500'; },
    },
  );

  const privacy = await runLevelScenario(
    {
      library_dashboard_notif_level_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
      library_dashboard_notif_inbound_cursor_v1: '100',
    },
    [
      {
        latest_id: 12,
        items: [
          { notification_id: 11, case_id: 91 },
          { notification_id: 12, case_id: 92, summary: '普通工单批次摘要' },
        ],
        inbound_latest_id: 102,
        inbound_items: [{ seq: 101 }, { seq: 102, message_preview: '普通私信批次正文' }],
      },
      {
        latest_id: 15,
        items: [
          { notification_id: 13, case_id: 93, reason_code: 'emergency', message_preview: '首条紧急工单正文' },
          { notification_id: 14, case_id: 94, reason_code: 'emergency', message_preview: '第二条紧急工单正文' },
          { notification_id: 15, case_id: 95, message_preview: '同批普通工单正文' },
        ],
        inbound_latest_id: 105,
        inbound_items: [
          { seq: 103, reason_code: 'emergency', message_preview: '首条紧急私信正文' },
          { seq: 104, reason_code: 'emergency', message_preview: '第二条紧急私信正文' },
          { seq: 105, message_preview: '同批普通私信正文' },
        ],
      },
      {
        latest_id: 16,
        items: [{ notification_id: 16, case_id: 96, summary: '单条工单摘要' }],
        inbound_latest_id: 106,
        inbound_items: [{ seq: 106, reason_code: 'emergency', reason_label: '紧急私信', message_preview: '单条紧急私信正文' }],
      },
    ],
  );

  console.log(JSON.stringify({ level1, level2, level3, switching, inbMultiTab, privacy }));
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

        # Level 1 assertions
        l1 = out["level1"]
        self.assertEqual(l1["barLevel"], "1")
        self.assertEqual(l1["pressed"], ["true", "false", "false"])
        self.assertEqual(
            l1["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10&after_inbound_id=100",
                "/dashboard/notifications/poll?after_id=11&after_inbound_id=102",
            ],
        )
        # Poll 1: fallback(case 50) + inbound(seq 102) [seq 101 deduped!]; Poll 2: inbound media(seq 103)
        self.assertEqual(len(l1["nativeCalls"]), 3)
        self.assertIn("智能客服兜底", l1["nativeCalls"][0]["title"])
        self.assertIn("新私信", l1["nativeCalls"][1]["title"])
        for idx, preview in enumerate(("静音舱报错", "几点开馆", "[图片消息]")):
            self.assertNotIn(preview, json.dumps(l1["nativeCalls"][idx], ensure_ascii=False))
            self.assertEqual(l1["toastBodies"][idx], preview)
        self.assertIn("图片消息", l1["nativeCalls"][2]["title"])
        self.assertEqual(l1["storage"]["library_dashboard_notif_inbound_cursor_v1"], "103")
        self.assertEqual(l1["newMsgEvents"], 2)

        # Level 2 (default) assertions
        l2 = out["level2"]
        self.assertEqual(l2["barLevel"], "2")
        self.assertEqual(l2["pressed"], ["false", "true", "false"])
        self.assertEqual(l2["fetchedUrls"], ["/dashboard/notifications/poll?after_id=10"])
        self.assertEqual(len(l2["nativeCalls"]), 1)
        self.assertIn("需人工跟进", l2["nativeCalls"][0]["title"])
        self.assertEqual(l2["storage"]["library_dashboard_notif_inbound_cursor_v1"], "250")

        # Level 3 assertions
        l3 = out["level3"]
        self.assertEqual(l3["barLevel"], "3")
        self.assertEqual(l3["pressed"], ["false", "false", "true"])
        self.assertEqual(len(l3["nativeCalls"]), 2)
        self.assertIn("服务不可用", l3["nativeCalls"][0]["title"])
        self.assertIn("紧急事项", l3["nativeCalls"][1]["title"])
        self.assertTrue(l3["nativeCalls"][1]["requireInteraction"])
        self.assertNotIn("停电求助", json.dumps(l3["nativeCalls"][1], ensure_ascii=False))
        self.assertEqual(l3["toastBodies"][1], "停电求助")
        self.assertEqual(l3["toastCount"], 2)  # Poll 1 non-emergency toasts suppressed!
        self.assertEqual(l3["newMsgEvents"], 2)  # Workbench auto-refresh still fires silently on poll 1 & poll 2
        self.assertEqual(l3["storage"]["library_dashboard_notif_cursor_v1"], "13")

        # Runtime switching assertions
        sw = out["switching"]
        self.assertEqual(
            sw["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10",
                "/dashboard/notifications/poll?after_id=10",  # L1 bootstrap omits after_inbound_id!
                "/dashboard/notifications/poll?after_id=10&after_inbound_id=200",
                "/dashboard/notifications/poll?after_id=10",  # L3->L2 sync poll absorbs item 11
                "/dashboard/notifications/poll?after_id=11",  # L2 catches item 12
            ],
        )
        self.assertEqual(len(sw["nativeCalls"]), 2)
        self.assertEqual(sw["toastBodies"], ["切换后新消息", "L2切回后新工单"])
        self.assertNotIn("切换后新消息", sw["nativeCalls"][0]["body"])
        self.assertNotIn("L2切回后新工单", sw["nativeCalls"][1]["body"])
        self.assertEqual(sw["barLevel"], "3")
        self.assertEqual(sw["pressed"], ["false", "false", "true"])

        # Multi-tab no-rewind on inbound cursor
        self.assertEqual(out["inbMultiTab"]["storage"]["library_dashboard_notif_inbound_cursor_v1"], "500")
        self.assertEqual(out["inbMultiTab"]["nativeCalls"], [])

        # System notifications keep the category and destination; only the workbench shows the preview.
        privacy = out["privacy"]
        cases = (
            ("2 条需人工回复私信", "普通工单批次摘要", "?view=cases&focus_case=92#case-92", False),
            ("2 条读者新消息", "普通私信批次正文", "?view=inbox#inbox-102", False),
            ("【含紧急】收到 3 条需人工回复私信", "第二条紧急工单正文", "?view=cases&focus_case=94#case-94", True),
            ("【含紧急】收到 3 条读者新消息", "第二条紧急私信正文", "?view=inbox#inbox-104", True),
            ("待人工回复", "单条工单摘要", "?view=cases&focus_case=96#case-96", False),
            ("紧急私信", "单条紧急私信正文", "?view=inbox#inbox-106", True),
        )
        self.assertEqual(len(privacy["nativeCalls"]), len(cases))
        for idx, (title, preview, target, urgent) in enumerate(cases):
            with self.subTest(title=title):
                native = privacy["nativeCalls"][idx]
                self.assertIn(title, native["title"])
                self.assertIn("馆员工作台", native["body"])
                self.assertNotIn(preview, json.dumps(native, ensure_ascii=False))
                self.assertIs(native["requireInteraction"], urgent)
                self.assertIn(preview, privacy["toastBodies"][idx])
                self.assertEqual(privacy["clickNavUrls"][idx], "https://dashboard.example/dashboard/librarian" + target)

if __name__ == "__main__":
    unittest.main()
