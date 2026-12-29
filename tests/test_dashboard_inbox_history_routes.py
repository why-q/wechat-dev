from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _inbox_row_count,
        _row_li,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _inbox_row_count,
        _row_li,
    )

class InboxProjectionTestsHistoryRoutes(_InboxProjectionTestsSupport):
    def test_inbox_history_route_auth_redaction_expiry_and_modal_js(self):
        import asyncio
        import base64
        import json
        import shutil
        import subprocess
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        from fastapi import FastAPI

        from support_backend import SupportPipeline
        from support_backend.auth import PERM_DRAFT_PRESET, PERM_VIEW_WORKBENCH
        from support_backend.dashboard import _LIBRARIAN_TABS_SCRIPT, create_dashboard_router

        def _get(app: FastAPI, target: str, headers: dict[str, str] | None = None) -> SimpleNamespace:
            parsed = urlsplit(target)
            raw_headers = [(b"host", b"dashboard.example")]
            if headers:
                raw_headers.extend(
                    (k.lower().encode("ascii"), v.encode("utf-8")) for k, v in headers.items()
                )
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": parsed.path,
                "raw_path": parsed.path.encode("ascii"),
                "query_string": parsed.query.encode("ascii"),
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            response_start: dict[str, object] = {}
            response_body = bytearray()

            async def receive():
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)
                elif message["type"] == "http.response.body":
                    response_body.extend(message.get("body", b""))

            asyncio.run(app(scope, receive, send))
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in response_start.get("headers", [])
            }
            return SimpleNamespace(
                status_code=response_start["status"],
                headers=resp_headers,
                text=response_body.decode("utf-8", errors="replace"),
            )

        now = [1_800_000_000.0]
        secret_kw = "SECRET_BETA_KW_88"
        secret_reader = "o_secret_route_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_route.db", clock=lambda: now[0], retention_seconds=7 * 86400)
            try:
                pipeline = SupportPipeline(
                    store,
                    auto_reply_enabled=False,
                    gray_enroll_keyword=secret_kw,
                )
                app = FastAPI()
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-pw",
                        librarian_password="",
                        public_origin="https://dashboard.example",
                    )
                )
                app.state.support_pipeline = pipeline

                store.create_dashboard_user(
                    username="lib_viewer",
                    display_name="阅览馆员",
                    password="lib-viewer-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH,),
                    department="circulation",
                )
                store.create_dashboard_user(
                    username="no_wb_user",
                    display_name="无工作台权限",
                    password="no-wb-user-pw",
                    role="librarian",
                    permissions=(PERM_DRAFT_PRESET,),
                )
                viewer_auth = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_viewer:lib-viewer-pw").decode("ascii")
                }
                no_wb_auth = {
                    "authorization": "Basic "
                    + base64.b64encode(b"no_wb_user:no-wb-user-pw").decode("ascii")
                }

                ev_q = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "rt-q1",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "请问电子资源校外怎么访问？<script>alert(1)</script>",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", "请问电子资源校外怎么访问？<script>alert(1)</script>"),
                    client_ip="",
                )
                ev_gray = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "rt-gray",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": secret_kw,
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", secret_kw, gray_enroll_keyword=secret_kw),
                    client_ip="",
                )
                ev_sub = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "event",
                        "event": "subscribe",
                        "msg_id": "rt-ev",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("event", "", event="subscribe"),
                    client_ip="",
                )

                # The latest message opens the conversation; the earlier question lives in its history.
                rendered = render_inbox(store)
                self.assertEqual(_inbox_row_count(rendered), 1)
                row = _row_li(rendered, ev_gray.seq)
                self.assertNotIn(secret_kw, rendered)
                self.assertNotIn("请问电子资源校外怎么访问？", row)
                self.assertIn(f'data-inbox-history-seq="{ev_gray.seq}" aria-haspopup="dialog"', row)

                session = _get(app, f"/dashboard/librarian/inbox/{ev_gray.seq}/history?scope=session", viewer_auth)
                self.assertEqual(session.status_code, 200)
                self.assertNotIn(secret_kw, session.text)
                self.assertNotIn(secret_reader, session.text)
                session_history = json.loads(session.text)
                self.assertEqual(session_history["topic_kind"], "session")
                self.assertEqual(
                    [(item["seq"], item["content"], item["is_current"]) for item in session_history["items"]
                     if item["role"] == "reader"],
                    [
                        (ev_q.seq, "请问电子资源校外怎么访问？<script>alert(1)</script>", False),
                        (ev_gray.seq, "测试名单信息内容不展示", True),
                    ],
                )

                # Auth & permission gates
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history").status_code, 401)
                self.assertEqual(
                    _get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", no_wb_auth).status_code,
                    403,
                )

                # Valid fetch returns no-store JSON with single-item new topic and zero reader_id
                ok = _get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", viewer_auth)
                self.assertEqual(ok.status_code, 200)
                self.assertIn("no-store", ok.headers.get("cache-control", ""))
                self.assertNotIn(secret_reader, ok.text)
                payload = json.loads(ok.text)
                self.assertTrue(payload["is_new_topic"])
                self.assertEqual(payload["total_items"], 1)
                self.assertEqual(payload["items"][0]["seq"], ev_q.seq)
                self.assertTrue(payload["items"][0]["is_current"])

                # Gray enroll message is redacted
                gray_res = _get(app, f"/dashboard/librarian/inbox/{ev_gray.seq}/history", viewer_auth)
                self.assertEqual(gray_res.status_code, 200)
                self.assertNotIn(secret_kw, gray_res.text)
                self.assertIn("测试名单信息内容不展示", gray_res.text)

                # Validation & 404 cases
                self.assertEqual(_get(app, "/dashboard/librarian/inbox/0/history", viewer_auth).status_code, 400)
                self.assertEqual(_get(app, "/dashboard/librarian/inbox/999999/history", viewer_auth).status_code, 404)
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_sub.seq}/history", viewer_auth).status_code, 404)

                # Expired (>7d) message returns 404
                now[0] += 8 * 24 * 3600
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", viewer_auth).status_code, 404)

                # Node.js runtime verification of inbox click -> history <dialog> rendering & close
                node_bin = shutil.which("node")
                if node_bin:
                    harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
let showModalCalls = 0;
let closeCalls = 0;
let focusRestored = 0;
function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    hidden: false,
    open: false,
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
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
    contains(target) {
      if (target === el) return true;
      return el.children.some(c => c.contains(target));
    },
    closest() { return null; },
    querySelector(sel) {
      for (const c of el.children) {
        if (sel.startsWith('.') && c.className.split(/\s+/).includes(sel.slice(1))) return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll() { return []; },
    showModal() { showModalCalls += 1; el.open = true; },
    close() { closeCalls += 1; el.open = false; el.dispatch('close', {}); },
    focus() { focusRestored += 1; },
    scrollIntoView() {},
  };
  return el;
}
const body = mkNode('body');
const ib = mkNode('div');
const trig = mkNode('button');
trig.setAttribute('data-inbox-history-seq', '42');
trig.closest = (sel) => (sel === 'button[data-inbox-history-seq]' ? trig : null);
ib.appendChild(trig);
global.location = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.history = { replaceState() {} };
global.window = {
  addEventListener() {},
  fetch(url) {
    fetched.push(url);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: 42,
        topic_kind: 'single',
        topic_label: '新话题',
        is_new_topic: true,
        reader_message_count: 1,
        total_items: 1,
        summary_text: '新话题 · 仅此 1 条历史记录',
        case: null,
        items: [{
          role: 'reader',
          role_label: '读者',
          sub_label: '',
          badge_tone: '',
          content: '测试<script>xss()</script>',
          time_short: '12-04 08:30',
          time_full: '2026-12-04 08:30 UTC+8',
          seq: 42,
          is_current: true,
          status: '',
        }],
      }),
    });
  },
  DOMParser: function() { this.parseFromString = () => ({ body: mkNode('body') }); },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  body,
  addEventListener() {},
  contains(n) { return body.contains(n) || ib.contains(n); },
  createElement(tag) { return mkNode(tag); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'inbox-history-dialog') return body.children.find(c => c.id === id) || null;
    return null;
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
(async () => {
  ib.dispatch('click', {
    target: trig,
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    preventDefault() {},
  });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const itemBody = dlg ? dlg.querySelector('.inbox-history-item-body') : null;
  const hint = dlg ? dlg.querySelector('.inbox-history-empty-hint') : null;
  const closeBtn = dlg ? dlg.querySelector('.inbox-history-close') : null;
  if (closeBtn) closeBtn.dispatch('click', {});
  console.log(JSON.stringify({
    fetched,
    showModalCalls,
    closeCalls,
    focusRestored,
    openAfterClose: dlg ? dlg.open : null,
    itemText: itemBody ? itemBody.textContent : '',
    hintText: hint ? hint.textContent : '',
  }));
})();
"""
                    out = subprocess.run(
                        [node_bin, "-e", harness],
                        input=_LIBRARIAN_TABS_SCRIPT,
                        text=True,
                        capture_output=True,
                        check=True,
                        timeout=10,
                    ).stdout
                    js_res = json.loads(out)
                    self.assertEqual(js_res["fetched"], ["/dashboard/librarian/inbox/42/history?scope=session"])
                    self.assertEqual(js_res["showModalCalls"], 1)
                    self.assertEqual(js_res["closeCalls"], 1)
                    self.assertEqual(js_res["focusRestored"], 1)
                    self.assertFalse(js_res["openAfterClose"])
                    self.assertEqual(js_res["itemText"], "测试<script>xss()</script>")
                    self.assertIn("新话题", js_res["hintText"])
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
