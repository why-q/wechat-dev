from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from support_backend.notifications import (
    NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL,
    NOTIFICATION_SCRIPT,
    build_announcement_target_url,
    should_notify_for_level,
)

if __package__:
    from tests._announcements_core_fixtures import (
        _AnnouncementNotificationHelperAndJsTestsSupport,
    )
else:
    from _announcements_core_fixtures import (
        _AnnouncementNotificationHelperAndJsTestsSupport,
    )

class AnnouncementNotificationHelperAndJsTests(_AnnouncementNotificationHelperAndJsTestsSupport):
    def test_target_url_and_announcement_notification_levels(self) -> None:
        self.assertEqual(build_announcement_target_url(42), "/dashboard/announcements#announcement-42")
        for lv in (NOTIFICATION_LEVEL_ALL, NOTIFICATION_LEVEL_MANUAL):
            self.assertTrue(should_notify_for_level(level=lv, item_kind="announcement"), msg=f"level={lv}")
        self.assertFalse(should_notify_for_level(level=NOTIFICATION_LEVEL_EMERGENCY, item_kind="announcement"))

    def test_notification_client_js_announcements_bootstrap_toasts_pagination_and_storage_sync(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT announcement test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runAnnScenario(initialStorage, responses, opts) {
  const storage = Object.assign({}, initialStorage || {});
  const fetchedUrls = [];
  const nativeCalls = [];
  const toasts = [];
  let newMsgEvents = 0;
  let storageHandler = null;
  let respIdx = 0;
  let scheduled = null;

  function mkEl(tag, attrs) {
    const listeners = {};
    return {
      tagName: String(tag || 'div').toUpperCase(),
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
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
  }

  const toastBox = mkEl('div');
  const origAppend = toastBox.appendChild.bind(toastBox);
  toastBox.appendChild = (card) => {
    const head = card.children[0];
    const badgeText = head && head.children[0] ? head.children[0].textContent : '';
    const titleEl = card.children[1];
    const footEl = card.children[card.children.length - 1];
    const linkEl = footEl && footEl.children && footEl.children[0] && footEl.children[0].tagName === 'A'
      ? footEl.children[0]
      : null;
    toasts.push({
      className: card.className,
      badgeText,
      title: titleEl ? titleEl.textContent : '',
      linkHref: linkEl ? linkEl.href : '',
      linkText: linkEl ? linkEl.textContent : '',
    });
    return origAppend(card);
  };

  const bar = mkEl('div', {
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elems = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': mkEl('button'),
    'dashboard-notif-label': mkEl('span'),
    'dashboard-notif-test': mkEl('button'),
    'dashboard-notif-toasts': toastBox,
  };

  function FakeNotif(title, nOpts) {
    nativeCalls.push({
      title,
      body: nOpts && nOpts.body,
      tag: nOpts && nOpts.tag,
      requireInteraction: Boolean(nOpts && nOpts.requireInteraction),
    });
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
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
    addEventListener(ev, fn) { if (ev === 'storage') storageHandler = fn; },
    dispatchEvent(ev) { if (ev && ev.type === 'dashboard:new-messages') newMsgEvents++; },
    focus() {},
  };
  global.document = {
    title: 'Librarian',
    hidden: false,
    getElementById(id) { return elems[id] || null; },
    querySelector() { return mkEl('span'); },
    createElement(tag) { return mkEl(tag); },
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
      await opts.scripted({ tick, flush, storage, triggerStorage: (e) => storageHandler && storageHandler(e) });
    } else {
      while (respIdx < responses.length && scheduled) {
        await tick();
      }
    }
    return {
      fetchedUrls,
      nativeCalls,
      toasts,
      newMsgEvents,
      finalAnnCursor: storage['library_dashboard_notif_announcement_cursor_v1'],
    };
  })();
}

(async () => {
  // 1) Bootstrap + pinned + resent + multi-item batch + self-skip + cross-tab storage sync
  const runLifecycle = (level) => runAnnScenario(
    {
      library_dashboard_notif_level_v1: level,
      library_dashboard_notif_cursor_v1: '0',
    },
    [
      // Poll 1: bootstrap (annCursor null -> sets cursor=5, zero alerts)
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 5, announcement_has_more: false, announcement_items: [] },
      // Poll 2: fresh pinned announcement (seq 6)
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 6, announcement_has_more: false,
        announcement_items: [{
          announcement_id: 10, publish_seq: 6, title: '寒假开馆安排',
          content_preview: '寒假期间主馆开放时间为 09:00-17:00',
          is_pinned: true, send_count: 1, is_resent: false,
          sender_name: '馆长室', published_hm: '10:30',
          target_url: '/dashboard/announcements#announcement-10',
        }],
      },
      // Poll 3: resent unpinned announcement (seq 7)
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 7, announcement_has_more: false,
        announcement_items: [{
          announcement_id: 11, publish_seq: 7, title: '值班表更新',
          content_preview: '周五晚班已微调',
          is_pinned: false, send_count: 2, is_resent: true,
          sender_name: '排班组', published_hm: '11:05',
          target_url: '/dashboard/announcements#announcement-11',
        }],
      },
      // Poll 4: self-sent announcement advances latest_seq to 8 with empty items
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 8, announcement_has_more: false, announcement_items: [] },
      // Poll 5: multi-item batch (1 pinned + 1 regular) -> picks pinned lead
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 10, announcement_has_more: false,
        announcement_items: [
          {
            announcement_id: 12, publish_seq: 9, title: '重要置顶通知',
            content_preview: '消防演练通知',
            is_pinned: true, send_count: 1, is_resent: false,
            sender_name: '管理员', published_hm: '14:00',
            target_url: '/dashboard/announcements#announcement-12',
          },
          {
            announcement_id: 13, publish_seq: 10, title: '普通通知',
            content_preview: '常规提醒',
            is_pinned: false, send_count: 1, is_resent: false,
            sender_name: '管理员', published_hm: '14:02',
            target_url: '/dashboard/announcements#announcement-13',
          },
        ],
      },
      // Poll 6: after cross-tab storage sync to 25 -> requests after_announcement_seq=25
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 25, announcement_has_more: false, announcement_items: [] },
    ],
    {
      scripted: async ({ tick, storage, triggerStorage }) => {
        await tick(); // Poll 2
        await tick(); // Poll 3
        await tick(); // Poll 4
        await tick(); // Poll 5
        // Simulate another tab advancing announcement cursor to 25 (and lower value 12 ignored)
        storage['library_dashboard_notif_announcement_cursor_v1'] = '25';
        triggerStorage({ key: 'library_dashboard_notif_announcement_cursor_v1' });
        await tick(); // Poll 6
      },
    },
  );

  const lifecycle = await runLifecycle('2');
  const emergency = await runLifecycle('3');

  // 2) Truncated pagination + multi-tab no-rewind
  const multiTabNoRewind = await runAnnScenario(
    {
      library_dashboard_notif_cursor_v1: '0',
      library_dashboard_notif_announcement_cursor_v1: '10',
    },
    [
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 20, announcement_has_more: true,
        announcement_items: [
          { announcement_id: 1, publish_seq: 12, title: '旧页公告', content_preview: 'old', is_pinned: false, is_resent: false },
        ],
      },
    ],
    {
      onFetch: (storage) => {
        storage['library_dashboard_notif_announcement_cursor_v1'] = '50';
      },
    },
  );

  // 3) DB reset (has_more=false, latest < cursor) resets cleanly
  const dbReset = await runAnnScenario(
    {
      library_dashboard_notif_cursor_v1: '0',
      library_dashboard_notif_announcement_cursor_v1: '500',
    },
    [
      { latest_id: 0, open_count: 0, emergency_count: 0, items: [], announcement_latest_seq: 2, announcement_has_more: false, announcement_items: [] },
      {
        latest_id: 0, open_count: 0, emergency_count: 0, items: [],
        announcement_latest_seq: 3, announcement_has_more: false,
        announcement_items: [
          { announcement_id: 3, publish_seq: 3, title: '重置后公告', content_preview: '恢复通知', is_pinned: false, is_resent: false, sender_name: '管理员', published_hm: '15:00' },
        ],
      },
    ],
  );

  console.log(JSON.stringify({ lifecycle, emergency, multiTabNoRewind, dbReset }));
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

        lc = out["lifecycle"]
        self.assertEqual(
            lc["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=5",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=6",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=7",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=8",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=25",
            ],
        )
        self.assertEqual(lc["finalAnnCursor"], "25")
        self.assertEqual(lc["newMsgEvents"], 3)
        self.assertEqual(len(lc["nativeCalls"]), 3)
        self.assertEqual(out["emergency"]["nativeCalls"], [])
        self.assertEqual(out["emergency"]["toasts"], [])
        self.assertEqual(out["emergency"]["newMsgEvents"], 3)
        self.assertEqual(out["emergency"]["fetchedUrls"], lc["fetchedUrls"])

        # Call 1: pinned announcement
        self.assertEqual(lc["nativeCalls"][0]["title"], "【置顶公告】寒假开馆安排")
        self.assertEqual(lc["nativeCalls"][0]["body"], "10:30 · 馆长室：寒假期间主馆开放时间为 09:00-17:00")
        self.assertEqual(lc["nativeCalls"][0]["tag"], "library-announcement-10-6")
        self.assertTrue(lc["nativeCalls"][0]["requireInteraction"])
        self.assertEqual(lc["toasts"][0]["badgeText"], "置顶公告")
        self.assertIn("notif-toast--fallback", lc["toasts"][0]["className"])
        self.assertEqual(lc["toasts"][0]["linkHref"], "/dashboard/announcements#announcement-10")
        self.assertEqual(lc["toasts"][0]["linkText"], "查看公告板 →")

        # Call 2: resent unpinned announcement
        self.assertEqual(lc["nativeCalls"][1]["title"], "【公告更新】值班表更新")
        self.assertEqual(lc["nativeCalls"][1]["tag"], "library-announcement-11-7")
        self.assertFalse(lc["nativeCalls"][1]["requireInteraction"])
        self.assertEqual(lc["toasts"][1]["badgeText"], "修订重发")
        self.assertIn("notif-toast--fallback", lc["toasts"][1]["className"])

        # Call 3: multi-item batch picks pinned lead (#announcement-12)
        self.assertIn("2 条公告通知", lc["nativeCalls"][2]["title"])
        self.assertTrue(lc["nativeCalls"][2]["requireInteraction"])
        self.assertEqual(lc["toasts"][2]["linkHref"], "/dashboard/announcements#announcement-12")

        # Multi-tab no-rewind
        self.assertEqual(out["multiTabNoRewind"]["finalAnnCursor"], "50")
        self.assertEqual(out["multiTabNoRewind"]["nativeCalls"], [])

        # DB reset
        self.assertEqual(
            out["dbReset"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=500",
                "/dashboard/notifications/poll?after_id=0&after_announcement_seq=2",
            ],
        )
        self.assertEqual(out["dbReset"]["finalAnnCursor"], "3")
        self.assertEqual(len(out["dbReset"]["nativeCalls"]), 1)
        self.assertEqual(out["dbReset"]["nativeCalls"][0]["title"], "【管理员公告】重置后公告")

if __name__ == "__main__":
    unittest.main()
