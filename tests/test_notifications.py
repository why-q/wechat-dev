"""Unit, store, responder-fallback, and route tests for browser notifications & manual-reply alerts."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_REVIEW_PRESET, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision
from support_backend.notifications import (
    FALLBACK_STAGE_PATHS,
    FOLLOWUP_STAGE_PATHS,
    NOTICE_TOAST_SCRIPT,
    NOTICE_TOAST_SCRIPT_SHA256,
    NOTIFICATION_SCRIPT,
    NOTIFICATION_SCRIPT_SHA256,
    STAFF_ACTION_STAGE_PATHS,
    classify_notification_reason,
)
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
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
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class NotificationClassificationTests(unittest.TestCase):
    def test_reason_classification_covers_all_manual_reply_paths(self):
        code, label, _ = classify_notification_reason(case_kind="emergency", stage_path="tier2_fallback")
        self.assertEqual((code, label), ("emergency", "紧急事项"))

        for stage in FALLBACK_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("fallback", "智能客服兜底"), msg=stage)

        for stage in STAFF_ACTION_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("staff_action", "需人工跟进"), msg=stage)

        for stage in FOLLOWUP_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("followup", "读者追问"), msg=stage)

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=2)
        self.assertEqual((code, label), ("followup", "读者追问"))

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=1)
        self.assertEqual((code, label), ("staff_todo", "待人工回复"))


class NotificationStoreAndResponderTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_incremental_poll_fallback_emergency_followup_and_ack_exclusion(self):
        # Initial empty poll
        init = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertEqual(init["latest_id"], 0)
        self.assertEqual(init["open_count"], 0)
        self.assertEqual(init["items"], [])

        # Historical case before client connects
        old_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-old",
            summary="历史遗留问题",
            latest_message="历史遗留问题详情",
        )
        # Bootstrap without after_id should not flood historical items
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertGreater(boot["latest_id"], 0)
        self.assertEqual(boot["open_count"], 1)
        self.assertEqual(boot["todo_count"], 1)
        self.assertEqual(boot["emergency_count"], 0)
        self.assertEqual(boot["items"], [])
        cursor = boot["latest_id"]

        # New fallback case via triage_runs + staff_cases
        ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-fallback",
                "msg_type": "text",
                "msg_id": "msg-fb-1",
                "content": "静音舱为什么预约不了？一直报错 500",
            },
            FilterDecision(category="question", reason="normal", normalized_text="静音舱为什么预约不了？一直报错 500"),
        )
        assert ing.batch is not None
        fb_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            summary="静音舱预约报错",
            latest_message="静音舱为什么预约不了？一直报错 500",
            source_batch_id=ing.batch.batch_id,
            source_event_seq=ing.seq,
        )
        self.store.record_triage_run(
            batch_id=ing.batch.batch_id,
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            generation=1,
            clarified_already=False,
            stage_path="tier2_fallback",
            reply_preview="已转人工处理",
            staff_case_id=fb_case.case_id,
        )

        # New emergency case
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-emg",
                "msg_type": "text",
                "msg_id": "msg-emg-1",
                "content": "四楼电梯突然卡住了，请立刻派人来！",
            },
            FilterDecision(category="emergency", reason="emergency_keyword", normalized_text="四楼电梯突然卡住了，请立刻派人来！"),
        )

        # Mark old_case as replied, then auto-close via reader ack -> MUST NOT trigger alert
        self.store.mark_staff_case_replied(old_case.case_id, reply_content="已处理完毕", operator_username="admin")
        self.store.close_replied_staff_case_on_ack(old_case.case_id, ack_text="谢谢老师")

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 2)
        self.assertEqual(polled["emergency_count"], 1)
        self.assertEqual(polled["todo_count"], 1)
        self.assertEqual(len(polled["items"]), 2)

        fb_item, emg_item = polled["items"]
        self.assertEqual(fb_item["case_id"], fb_case.case_id)
        self.assertEqual(fb_item["reason_code"], "fallback")
        self.assertEqual(fb_item["reason_label"], "智能客服兜底")
        self.assertEqual(fb_item["stage_path"], "tier2_fallback")
        self.assertIn(
            fb_item["target_url"],
            (
                f"/dashboard/librarian?view=cases#case-{fb_case.case_id}",
                f"/dashboard/librarian?view=cases&focus_case={fb_case.case_id}#case-{fb_case.case_id}",
            ),
        )
        self.assertIn("静音舱", fb_item["message_preview"])

        self.assertEqual(emg_item["reason_code"], "emergency")
        self.assertEqual(emg_item["reason_label"], "紧急事项")

        # Strict PII check: never expose reader_id or account_id anywhere in payload
        serialized = json.dumps(polled, ensure_ascii=False)
        self.assertNotIn("secret-openid", serialized)
        self.assertNotIn("acct-1", serialized)

        # Advance cursor -> empty on repeat poll
        cursor = polled["latest_id"]
        again = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(again["items"], [])

        # Staff replies to fb_case (status -> replied), then reader follows up (status -> open)
        self.store.mark_staff_case_replied(fb_case.case_id, reply_content="请提供学号", operator_username="admin")
        self.store.append_followup_to_staff_case(
            fb_case.case_id,
            merged_text="我的学号是 20240001，现在还是进不去",
        )
        followup_poll = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(len(followup_poll["items"]), 1)
        fu_item = followup_poll["items"][0]
        self.assertEqual(fu_item["case_id"], fb_case.case_id)
        self.assertEqual(fu_item["reason_code"], "followup")
        self.assertEqual(fu_item["reason_label"], "读者追问")

    def test_responder_tier2_fallback_produces_notification(self):
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        cursor = boot["latest_id"]

        responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([]),
            decision_client=None,
            knowledge_responder=None,
        )
        pipeline = SupportPipeline(
            self.store,
            auto_reply_enabled=False,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome,
            plan,
            deliver_reply_fn=pipeline.deliver_reply,
        )

        async def _run():
            await pipeline.start()
            try:
                res = pipeline.ingest_sync(
                    {
                        "to_user": "acct-live",
                        "from_user": "openid-reader-99",
                        "msg_type": "text",
                        "msg_id": "msg-fallback-e2e",
                        "content": "我想咨询一个语料里没有的新设备预约流程",
                    }
                )
                await pipeline.process_ingest_side_effects(res, {"to_user": "acct-live", "from_user": "openid-reader-99"})
                await asyncio.sleep(0.05)
            finally:
                await pipeline.stop()

        asyncio.run(_run())

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 1)
        self.assertEqual(len(polled["items"]), 1)
        self.assertEqual(polled["items"][0]["reason_code"], "fallback")
        self.assertEqual(polled["items"][0]["reason_label"], "智能客服兜底")
        self.assertNotIn("openid-reader-99", json.dumps(polled, ensure_ascii=False))


class NotificationRouteAndCSPTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.client = _ASGIClient(self.app)
        self.store.create_dashboard_user(
            username="reviewer_only",
            password="reviewer-password",
            display_name="模板审核员",
            role="librarian",
            permissions=(PERM_REVIEW_PRESET,),
        )
        self.store.create_dashboard_user(
            username="duty_staff",
            password="duty-password",
            display_name="值班馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_poll_endpoint_auth_rbac_validation_and_headers(self):
        # Unauthenticated -> 401
        unauth = self.client.request("GET", "/dashboard/notifications/poll")
        self.assertEqual(unauth.status_code, 401)

        # Insecure HTTP -> 404
        http_resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
            scheme="http",
        )
        self.assertEqual(http_resp.status_code, 404)

        # Reviewer without view_workbench -> 403
        denied = self.client.request(
            "GET",
            "/dashboard/notifications/poll",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(denied.status_code, 403)

        # Invalid cursor -> 400
        bad_cursor = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=-1",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(bad_cursor.status_code, 400)

        bad_str = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=abc",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(bad_str.status_code, 400)

        # Create one open fallback case and verify admin & duty_staff can poll
        case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="openid-secret-xyz",
            summary="无法续借古籍",
            latest_message="古籍续借系统提示权限不足",
        )
        ok_admin = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertEqual(ok_admin.status_code, 200)
        self.assertEqual(ok_admin.headers["cache-control"], "no-store")
        self.assertEqual(ok_admin.headers["x-content-type-options"], "nosniff")
        data = json.loads(ok_admin.text)
        self.assertEqual(data["open_count"], 1)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["case_id"], case.case_id)
        self.assertEqual(
            data["items"][0]["target_url"],
            f"/dashboard/librarian?view=cases&focus_case={case.case_id}#case-{case.case_id}",
        )
        self.assertNotIn("openid-secret-xyz", ok_admin.text)

        ok_staff = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_id=0",
            headers={"authorization": _basic_auth("duty_staff", "duty-password")},
        )
        self.assertEqual(ok_staff.status_code, 200)

    def test_dashboard_pages_embed_notification_ui_case_anchors_and_strict_csp(self):
        case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="openid-anchor-1",
            summary="研讨间空调故障",
            latest_message="三楼研讨间 302 空调不制冷",
        )
        expected_hash = f"'sha256-{NOTIFICATION_SCRIPT_SHA256}'"

        for path in ("/dashboard/admin", "/dashboard/librarian", "/dashboard/admin/users"):
            resp = self.client.request(
                "GET",
                path,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn('id="dashboard-notif-bar"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-toggle"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-test"', resp.text, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn('data-notif-open-badge', resp.text, msg=path)
            self.assertIn(NOTIFICATION_SCRIPT, resp.text, msg=path)
            self.assertIn(expected_hash, resp.headers["content-security-policy"], msg=path)

        # Verify case anchor ID exists on librarian workbench
        lib_page = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"authorization": _basic_auth("admin", "admin-test-password")},
        )
        self.assertIn(f'id="case-{case.case_id}"', lib_page.text)

        # Reviewer-only user on /dashboard/presets does NOT receive notification UI/script
        presets_page = self.client.request(
            "GET",
            "/dashboard/presets",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(presets_page.status_code, 200)
        self.assertNotIn('id="dashboard-notif-bar"', presets_page.text)
        self.assertNotIn(NOTIFICATION_SCRIPT, presets_page.text)

        # Login page does NOT include notification bar or script
        login_page = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn('id="dashboard-notif-bar"', login_page.text)
        self.assertNotIn(NOTIFICATION_SCRIPT, login_page.text)

    def test_notification_client_js_burst_pagination_and_db_reset_cursor(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTIFICATION_SCRIPT cursor test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(initialCursor, responses) {
  const storage = {};
  if (initialCursor !== null) {
    storage['library_dashboard_notif_cursor_v1'] = String(initialCursor);
  }
  const fetchedUrls = [];
  const nativeCalls = [];
  let respIdx = 0;
  let scheduledCallback = null;

  function makeEl(attrs) {
    const el = {
      attributes: Object.assign({}, attrs || {}),
      children: [],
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
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
      querySelector() { return null; },
    };
    return el;
  }

  const bar = makeEl({
    'data-poll-url': '/dashboard/notifications/poll',
    'data-icon-url': '/icon.png',
    'data-initial-open': '0',
    'data-initial-emergency': '0',
  });
  const elements = {
    'dashboard-notif-bar': bar,
    'dashboard-notif-toggle': makeEl(),
    'dashboard-notif-label': makeEl(),
    'dashboard-notif-test': makeEl(),
    'dashboard-notif-toasts': makeEl(),
  };

  function FakeNotification(title, opts) {
    nativeCalls.push({ title, body: opts && opts.body, tag: opts && opts.tag });
  }
  FakeNotification.permission = 'granted';
  FakeNotification.requestPermission = () => Promise.resolve('granted');

  global.window = {
    Notification: FakeNotification,
    isSecureContext: true,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
    addEventListener() {},
    focus() {},
  };
  global.document = {
    title: 'Dashboard',
    hidden: false,
    getElementById(id) { return elements[id] || null; },
    querySelector() { return makeEl(); },
    createElement() { return makeEl(); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => {
    if (ms >= 10000) scheduledCallback = fn;
    return 1;
  };
  global.clearTimeout = () => {};
  global.fetch = (url) => {
    fetchedUrls.push(url);
    const payload = responses[respIdx++];
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(payload),
    });
  };

  eval(scriptSrc);

  return (async () => {
    // Wait microtasks for initial pollOnce()
    for (let i = 0; i < 10; i++) await Promise.resolve();
    while (respIdx < responses.length && scheduledCallback) {
      const fn = scheduledCallback;
      scheduledCallback = null;
      fn();
      for (let i = 0; i < 10; i++) await Promise.resolve();
    }
    return {
      fetchedUrls,
      nativeCalls,
      finalCursor: storage['library_dashboard_notif_cursor_v1'],
    };
  })();
}

(async () => {
  // Scenario 1: >20 burst (25 items: first page 101..120 with latest_id=125, second page 121..125)
  const page1 = [];
  for (let i = 101; i <= 120; i++) {
    page1.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const page2 = [];
  for (let i = 121; i <= 125; i++) {
    page2.push({ notification_id: i, case_id: i, reason_code: 'staff_todo', reason_label: '待人工回复', message_preview: 'msg ' + i });
  }
  const burst = await runScenario(100, [
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page1 },
    { latest_id: 125, open_count: 25, emergency_count: 0, items: page2 },
  ]);

  // Scenario 2: has_more=true with smaller page size
  const hasMore = await runScenario(10, [
    { latest_id: 30, has_more: true, open_count: 2, emergency_count: 0, items: [
      { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'a' },
      { notification_id: 12, case_id: 12, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'b' },
    ]},
    { latest_id: 30, has_more: false, open_count: 2, emergency_count: 0, items: [
      { notification_id: 30, case_id: 30, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'c' },
    ]},
  ]);

  // Scenario 3: DB reset (client cursor=500, server latest_id=3 -> resets to 3, then receives item 4)
  const dbReset = await runScenario(500, [
    { latest_id: 3, open_count: 0, emergency_count: 0, items: [] },
    { latest_id: 4, open_count: 1, emergency_count: 0, items: [
      { notification_id: 4, case_id: 4, reason_code: 'emergency', reason_label: '紧急事项', message_preview: 'after reset' },
    ]},
  ]);

  // Scenario 4: Multi-tab race where another tab advances localStorage cursor to 100 while this tab
  // receives a truncated (has_more=true) older page with latest_id=25 < 100 -> MUST NOT rewind cursor!
  const multiTabNoRewind = await (async () => {
    const store = {
      library_dashboard_notif_enabled_v1: '1',
      library_dashboard_notif_cursor_v1: '10',
    };
    const fetchedUrls = [];
    const nativeCalls = [];
    function mkEl(attrs) {
      return {
        attributes: Object.assign({}, attrs || {}),
        textContent: '',
        hidden: false,
        disabled: false,
        title: '',
        className: '',
        classList: { toggle() {}, add() {}, remove() {} },
        getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        addEventListener() {},
        appendChild(c) { c.parentNode = this; return c; },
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
    function FakeNotif(title, opts) { nativeCalls.push({ title, opts }); }
    FakeNotif.permission = 'granted';
    global.window = {
      Notification: FakeNotif,
      isSecureContext: true,
      localStorage: {
        getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
        setItem(k, v) { store[k] = String(v); },
      },
      location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', hash: '' },
      addEventListener() {},
      focus() {},
    };
    global.document = {
      title: 'Test',
      hidden: false,
      getElementById(id) { return elems[id] || null; },
      querySelector() { return mkEl(); },
      createElement() { return mkEl(); },
      addEventListener() {},
    };
    global.setTimeout = () => 1;
    global.clearTimeout = () => {};
    global.fetch = (url) => {
      fetchedUrls.push(url);
      // Simulate another tab advancing localStorage cursor to 100 while fetch is in flight
      store.library_dashboard_notif_cursor_v1 = '100';
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          latest_id: 25,
          has_more: true,
          open_count: 5,
          emergency_count: 0,
          items: [
            { notification_id: 11, case_id: 11, reason_code: 'fallback', reason_label: '智能客服兜底', message_preview: 'old' },
          ],
        }),
      });
    };
    eval(scriptSrc);
    for (let j = 0; j < 10; j++) await Promise.resolve();
    return { fetchedUrls, nativeCalls, finalCursor: store.library_dashboard_notif_cursor_v1 };
  })();

  console.log(JSON.stringify({ burst, hasMore, dbReset, multiTabNoRewind }));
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

        # Burst: first poll advances to 120 (not 125!), second poll requests after_id=120 and catches 121..125
        self.assertEqual(
            out["burst"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=100",
                "/dashboard/notifications/poll?after_id=120",
            ],
        )
        self.assertEqual(out["burst"]["finalCursor"], "125")
        self.assertEqual(len(out["burst"]["nativeCalls"]), 2)
        self.assertIn("20 条", out["burst"]["nativeCalls"][0]["title"])
        self.assertIn("5 条", out["burst"]["nativeCalls"][1]["title"])

        # Explicit has_more=true: advances only to max item ID (12), then polls after_id=12
        self.assertEqual(
            out["hasMore"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=10",
                "/dashboard/notifications/poll?after_id=12",
            ],
        )
        self.assertEqual(out["hasMore"]["finalCursor"], "30")
        self.assertEqual(len(out["hasMore"]["nativeCalls"]), 2)

        # DB reset: cursor=500 with latest_id=3 resets to 3, next poll requests after_id=3 and notifies item 4
        self.assertEqual(
            out["dbReset"]["fetchedUrls"],
            [
                "/dashboard/notifications/poll?after_id=500",
                "/dashboard/notifications/poll?after_id=3",
            ],
        )
        self.assertEqual(out["dbReset"]["finalCursor"], "4")
        self.assertEqual(len(out["dbReset"]["nativeCalls"]), 1)
        self.assertIn("紧急事项", out["dbReset"]["nativeCalls"][0]["title"])

        # Multi-tab truncated page: cursor stays at 100 (NOT rewound to 25) and no duplicate alerts fire
        self.assertEqual(out["multiTabNoRewind"]["finalCursor"], "100")
        self.assertEqual(out["multiTabNoRewind"]["nativeCalls"], [])

    def test_notification_url_helper_and_client_js_focus_case_normalization(self):
        import shutil
        import subprocess
        from support_backend.notifications import build_case_target_url

        self.assertEqual(
            build_case_target_url(42),
            "/dashboard/librarian?view=cases&focus_case=42#case-42",
        )
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin)
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');
const toastHrefs = [];
const clickNavUrls = [];
function makeEl(attrs) {
  const listeners = {};
  return {
    attributes: Object.assign({}, attrs || {}),
    children: [],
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
    trigger(ev, e) { if (listeners[ev]) listeners[ev](e); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
    querySelector() { return null; },
  };
}
const toasts = makeEl();
const bar = makeEl({
  'data-poll-url': '/dashboard/notifications/poll',
  'data-icon-url': '/icon.png',
  'data-initial-open': '0',
  'data-initial-emergency': '0',
});
const elements = {
  'dashboard-notif-bar': bar,
  'dashboard-notif-toggle': makeEl(),
  'dashboard-notif-label': makeEl(),
  'dashboard-notif-test': makeEl(),
  'dashboard-notif-toasts': toasts,
};
const createdLinks = [];
function FakeNotification(title, opts) {}
FakeNotification.permission = 'granted';
const loc = {
  _href: 'https://dashboard.example/dashboard/admin',
  get href() { return this._href; },
  set href(v) { this._href = v; clickNavUrls.push(v); },
  pathname: '/dashboard/admin',
  hash: '',
};
global.window = {
  Notification: FakeNotification,
  isSecureContext: true,
  localStorage: {
    _s: { library_dashboard_notif_cursor_v1: '10' },
    getItem(k) { return Object.prototype.hasOwnProperty.call(this._s, k) ? this._s[k] : null; },
    setItem(k, v) { this._s[k] = String(v); },
  },
  location: loc,
  addEventListener() {},
  focus() {},
};
global.document = {
  title: 'Admin',
  hidden: false,
  getElementById(id) { return elements[id] || null; },
  querySelector() { return makeEl(); },
  createElement(tag) {
    const el = makeEl();
    if (tag === 'a') createdLinks.push(el);
    return el;
  },
  addEventListener() {},
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
global.fetch = () => Promise.resolve({
  ok: true,
  status: 200,
  json: () => Promise.resolve({
    latest_id: 11,
    open_count: 1,
    emergency_count: 0,
    items: [{
      notification_id: 11,
      case_id: 77,
      reason_code: 'fallback',
      reason_label: '智能客服兜底',
      message_preview: '测试翻页定位',
      target_url: '/dashboard/librarian?view=cases#case-77',
    }],
  }),
});
eval(scriptSrc);
(async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
  createdLinks.forEach((a) => {
    toastHrefs.push(a.href);
    a.trigger('click', { preventDefault() {} });
  });
  console.log(JSON.stringify({ toastHrefs, clickNavUrls }));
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
        self.assertEqual(out["toastHrefs"], ["/dashboard/librarian?view=cases&focus_case=77#case-77"])
        self.assertEqual(
            out["clickNavUrls"],
            ["https://dashboard.example/dashboard/librarian?view=cases&focus_case=77#case-77"],
        )

    def test_notice_toast_script_injected_and_csp_hashed_for_all_authenticated_pages(self):
        notice_hash = f"'sha256-{NOTICE_TOAST_SCRIPT_SHA256}'"
        for path in ("/dashboard/admin", "/dashboard/librarian", "/dashboard/presets", "/dashboard/admin/models"):
            resp = self.client.request(
                "GET",
                path,
                headers={"authorization": _basic_auth("admin", "admin-test-password")},
            )
            self.assertEqual(resp.status_code, 200, msg=path)
            self.assertIn('id="dashboard-notif-toasts"', resp.text, msg=path)
            self.assertIn(NOTICE_TOAST_SCRIPT, resp.text, msg=path)
            self.assertIn(notice_hash, resp.headers["content-security-policy"], msg=path)

        # Reviewer-only user also receives the in-page notice toast region & script (without polling script)
        presets_page = self.client.request(
            "GET",
            "/dashboard/presets",
            headers={"authorization": _basic_auth("reviewer_only", "reviewer-password")},
        )
        self.assertEqual(presets_page.status_code, 200)
        self.assertIn('id="dashboard-notif-toasts"', presets_page.text)
        self.assertIn(NOTICE_TOAST_SCRIPT, presets_page.text)
        self.assertIn(notice_hash, presets_page.headers["content-security-policy"])
        self.assertNotIn(NOTIFICATION_SCRIPT, presets_page.text)

        # Login page keeps inline form error without notice toast script
        login_page = self.client.request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn(NOTICE_TOAST_SCRIPT, login_page.text)

    def test_notice_toast_client_js_promotes_page_notices_without_browser_notification(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTICE_TOAST_SCRIPT test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  return {
    tagName: (tag || 'div').toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    children: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev) { (listeners[ev] || []).forEach((fn) => fn({})); },
    classList: {
      contains(cls) { return false; },
    },
  };
}

function mkNotice(classes, role, text, insideCard) {
  const clsSet = new Set(classes);
  const el = mkEl('p');
  el.className = classes.join(' ');
  el.textContent = text;
  if (role) el.setAttribute('role', role);
  el.classList = { contains: (c) => clsSet.has(c) };
  el.closest = (sel) => (insideCard ? { tagName: 'SECTION' } : null);
  return el;
}

const okNotice = mkNotice(['form-notice'], 'status', '模型配置已保存并立即热生效。', false);
const warnNotice = mkNotice(['form-notice', 'form-notice--warn'], 'status', '部分字段已使用默认值。', false);
const errNotice = mkNotice(['form-notice', 'form-notice--error'], 'alert', '保存失败：模型名称不能为空。', false);
const inlineCardNotice = mkNotice(['form-notice', 'form-notice--error'], 'alert', '沙盒执行异常：timeout', true);

const toasts = mkEl('div');
const mainEl = {
  querySelectorAll(sel) {
    if (sel === 'p.form-notice') return [okNotice, warnNotice, errNotice, inlineCardNotice];
    return [];
  },
};

let nativeNotifCalls = 0;
const timers = [];

global.window = {
  Notification: function () { nativeNotifCalls += 1; },
};
global.document = {
  getElementById(id) {
    if (id === 'dashboard-notif-toasts') return toasts;
    if (id === 'main-content') return mainEl;
    return null;
  },
  createElement(tag) { return mkEl(tag); },
};
global.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };

eval(scriptSrc);

const cards = toasts.children.map((card) => ({
  className: card.className,
  role: card.getAttribute('role'),
  badgeClass: card.children[0].children[0].className,
  badgeText: card.children[0].children[0].textContent,
  title: card.children[1].textContent,
}));

// Click close button on error card (index 2)
toasts.children[2].children[0].children[1].trigger('click');
const afterCloseCount = toasts.children.length;

// Fire auto-dismiss timers for ok & warn cards
timers.forEach((t) => t.fn());
const afterTimersCount = toasts.children.length;

console.log(JSON.stringify({
  nativeNotifCalls,
  cards,
  timerDelays: timers.map((t) => t.ms),
  promotedFlags: [
    okNotice.hidden && okNotice.getAttribute('data-promoted-toast') === '1',
    warnNotice.hidden && warnNotice.getAttribute('data-promoted-toast') === '1',
    errNotice.hidden && errNotice.getAttribute('data-promoted-toast') === '1',
  ],
  inlineCardUntouched: !inlineCardNotice.hidden && inlineCardNotice.getAttribute('data-promoted-toast') === null,
  afterCloseCount,
  afterTimersCount,
}));
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=NOTICE_TOAST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["nativeNotifCalls"], 0)
        self.assertEqual(len(out["cards"]), 3)
        self.assertEqual(out["cards"][0]["className"], "notif-toast notif-toast--notice notif-toast--success")
        self.assertEqual(out["cards"][0]["badgeText"], "操作反馈")
        self.assertEqual(out["cards"][0]["title"], "模型配置已保存并立即热生效。")
        self.assertEqual(out["cards"][1]["className"], "notif-toast notif-toast--notice notif-toast--fallback")
        self.assertEqual(out["cards"][1]["badgeText"], "操作提示")
        self.assertEqual(out["cards"][2]["className"], "notif-toast notif-toast--notice notif-toast--urgent")
        self.assertEqual(out["cards"][2]["role"], "alert")
        self.assertEqual(out["cards"][2]["badgeText"], "操作失败")
        self.assertEqual(out["timerDelays"], [8000, 12000])
        self.assertEqual(out["promotedFlags"], [True, True, True])
        self.assertTrue(out["inlineCardUntouched"])
        self.assertEqual(out["afterCloseCount"], 2)
        self.assertEqual(out["afterTimersCount"], 0)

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

                # Pagination test: 5 distinct alertable transitions interleaved with suppressed downs, limit=2
                burst = []
                for round_i in range(5):
                    burst.append({"service_key": "cloud_hosting", "status": "ok", "summary": "ok"})
                    burst.append({
                        "service_key": "rag_llm_api",
                        "status": "down",
                        "error_code": "fb_noise",
                        "summary": "fallback noise",
                        "detail": {"has_fallback": True},
                    })
                    burst.append({
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": f"outage_{round_i}",
                        "summary": f"outage #{round_i}",
                    })
                    burst.append({
                        "service_key": "cloud_hosting",
                        "status": "down",
                        "error_code": f"outage_{round_i}_dup",
                        "summary": "consecutive down",
                    })
                burst.append({"service_key": "sqlite_store", "status": "ok", "summary": "trailing ok"})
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
  global.setTimeout = (fn, ms) => { if (ms >= 10000) scheduled = fn; return 1; };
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
                        ("cloud_hosting", "ch_1"),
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


if __name__ == "__main__":
    unittest.main()
