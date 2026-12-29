from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import format_inbox_history_payload
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )

class InboxProjectionTestsHistoryPermissions(_InboxProjectionTestsSupport):
    def test_inbox_history_excludes_shadow_replies_until_promoted(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        reader = "o_secret_shadow_hist_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_shadow.db", clock=lambda: now[0])
            try:
                # 1) Standalone message with shadow auto-reply -> only the 1 reader message appears
                m1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "闭馆时间是几点？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="闭馆时间是几点？"),
                    client_ip="",
                )
                assert m1.batch is not None
                store.commit_batch_generation(
                    m1.batch.batch_id,
                    m1.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                shadow_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m1.batch.batch_id,
                    content="闭馆时间为 22:00（影子拟回复）。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )

                h1 = format_inbox_history_payload(store.get_inbox_message_history(m1.seq))  # type: ignore[arg-type]
                self.assertTrue(h1["is_new_topic"])
                self.assertEqual(h1["total_items"], 1)
                self.assertEqual([(it["role"], it["content"]) for it in h1["items"]], [("reader", "闭馆时间是几点？")])
                self.assertIn("仅此 1 条", h1["summary_text"])

                # Promoting shadow -> sent includes it in history
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        shadow_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        operator_username="alice",
                        now_epoch=now[0] + 10,
                    )
                )
                h1_after = format_inbox_history_payload(store.get_inbox_message_history(m1.seq))  # type: ignore[arg-type]
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h1_after["items"]],
                    [
                        ("reader", "闭馆时间是几点？"),
                        ("auto", "闭馆时间为 22:00（影子拟回复）。"),
                    ],
                )
                self.assertIn("alice 确认发送", h1_after["items"][1]["role_label"])

                # 2) A shadow clarification draft is not part of the conversation.
                now[0] += 60
                m2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "预约",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="预约"),
                    client_ip="",
                )
                assert m2.batch is not None
                store.commit_batch_generation(
                    m2.batch.batch_id,
                    m2.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=m2.batch.batch_id,
                    content="影子追问不应出现在历史记录",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                h2 = format_inbox_history_payload(store.get_inbox_message_history(m2.seq))  # type: ignore[arg-type]
                self.assertEqual(h2["total_items"], 1)
                self.assertEqual([(it["role"], it["content"]) for it in h2["items"]], [("reader", "预约")])

                # 3) Staff case with shadow fallback hides shadow auto-reply while keeping actual staff reply
                now[0] += 60
                m3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-3",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "借阅证扣费核查",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="借阅证扣费核查"),
                    client_ip="",
                )
                assert m3.batch is not None
                store.commit_batch_generation(
                    m3.batch.batch_id,
                    m3.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                case = store.create_staff_case(
                    account_id="library",
                    reader_id=reader,
                    summary="借阅证扣费核查",
                    latest_message="借阅证扣费核查",
                    source_batch_id=m3.batch.batch_id,
                    source_event_seq=m3.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="影子兜底提示不应展示",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="馆员已为您处理完成。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0] + 20,
                )
                h3 = format_inbox_history_payload(store.get_inbox_message_history(m3.seq))  # type: ignore[arg-type]
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h3["items"]],
                    [
                        ("reader", "借阅证扣费核查"),
                        ("staff", "馆员已为您处理完成。"),
                    ],
                )
            finally:
                store.close()

    def test_inbox_history_reply_payload_permissions_quota_json_post_and_modal_runtime(self):
        import asyncio
        import base64
        import json
        import shutil
        import subprocess
        from types import SimpleNamespace
        from urllib.parse import urlencode, urlsplit

        from fastapi import FastAPI

        from support_backend import SupportPipeline
        from support_backend.auth import (
            PERM_DRAFT_PRESET,
            PERM_REPLY_READER,
            PERM_VIEW_WORKBENCH,
        )
        from support_backend.dashboard import _LIBRARIAN_TABS_SCRIPT, create_dashboard_router
        from support_backend.dashboard_inbox import format_inbox_history_payload

        def _req(
            app: FastAPI,
            method: str,
            target: str,
            *,
            headers: dict[str, str] | None = None,
            body: bytes = b"",
        ) -> SimpleNamespace:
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
                "method": method,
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
        secret_reader = "o_secret_hist_reply_reader"
        sent_messages: list[tuple[str, str]] = []
        send_should_fail = [False]

        def _fake_send(reader_id: str, text: str) -> dict[str, object]:
            if send_should_fail[0]:
                return {"ok": False, "errcode": 50001, "errmsg": "mock fail"}
            sent_messages.append((reader_id, text))
            return {"ok": True, "errcode": 0, "errmsg": "ok"}

        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_reply.db", clock=lambda: now[0])
            try:
                pipeline = SupportPipeline(
                    store,
                    auto_reply_enabled=False,
                    send_text_fn=_fake_send,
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
                    username="lib_readonly",
                    display_name="只读馆员",
                    password="lib-readonly-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH,),
                )
                store.create_dashboard_user(
                    username="lib_replier",
                    display_name="前台馆员",
                    password="lib-replier-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH, PERM_REPLY_READER, PERM_DRAFT_PRESET),
                )
                ro_hdr = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_readonly:lib-readonly-pw").decode("ascii")
                }
                rep_hdr = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_replier:lib-replier-pw").decode("ascii")
                }
                json_post_hdr = {
                    **rep_hdr,
                    "origin": "https://dashboard.example",
                    "content-type": "application/x-www-form-urlencoded",
                    "accept": "application/json",
                }
                form_post_hdr = {
                    **rep_hdr,
                    "origin": "https://dashboard.example",
                    "content-type": "application/x-www-form-urlencoded",
                }

                ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hr-q1",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "请问借阅证丢失怎么补办？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", "请问借阅证丢失怎么补办？"),
                    client_ip="",
                )

                # 1) Store payload includes sanitized reply_quota (zero reader_id)
                raw_hist = store.get_inbox_message_history(ev.seq)
                assert raw_hist is not None
                self.assertNotIn(secret_reader, json.dumps(raw_hist, ensure_ascii=False))
                self.assertTrue(raw_hist["reply_quota"]["can_reply"])
                self.assertEqual(raw_hist["reply_quota"]["sent_in_window"], 0)

                # 2) Viewer without PERM_REPLY_READER gets reply.permitted=False
                ro_res = _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=ro_hdr)
                self.assertEqual(ro_res.status_code, 200)
                ro_data = json.loads(ro_res.text)
                self.assertFalse(ro_data["reply"]["permitted"])
                self.assertFalse(ro_data["reply"]["can_reply"])

                # 3) Librarian with PERM_REPLY_READER gets reply composer metadata
                rep_res = _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr)
                self.assertEqual(rep_res.status_code, 200)
                self.assertNotIn(secret_reader, rep_res.text)
                rep_data = json.loads(rep_res.text)
                self.assertTrue(rep_data["reply"]["permitted"])
                self.assertTrue(rep_data["reply"]["can_reply"])
                self.assertTrue(rep_data["reply"]["can_draft_preset"])
                self.assertEqual(rep_data["reply"]["action"], f"/dashboard/librarian/inbox/{ev.seq}/reply")
                self.assertEqual(rep_data["reply"]["quota_tone"], "good")
                self.assertIn("可回复", rep_data["reply"]["quota_badge"])
                self.assertIn("0/5", rep_data["reply"]["quota_badge"])
                self.assertNotIn("字节", rep_res.text)

                # 4) Empty reply returns 400 JSON with plain message
                bad_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "   "}).encode("utf-8"),
                )
                self.assertEqual(bad_res.status_code, 400)
                bad_body = json.loads(bad_res.text)
                self.assertFalse(bad_body["ok"])
                self.assertEqual(bad_body["result"], "invalid")
                self.assertNotIn("字节", bad_body["message"])

                # 5) Send failure returns 502 JSON without recording sent reply
                send_should_fail[0] = True
                fail_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "请携带身份证件前往总服务台补办。"}).encode("utf-8"),
                )
                self.assertEqual(fail_res.status_code, 502)
                fail_body = json.loads(fail_res.text)
                self.assertFalse(fail_body["ok"])
                self.assertEqual(fail_body["result"], "send-failed")
                send_should_fail[0] = False

                # 6) Valid JSON reply succeeds, sends WeChat reply, and updates history + quota
                now[0] += 30
                ok_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "请携带校园卡或身份证件前往总服务台补办。"}).encode("utf-8"),
                )
                self.assertEqual(ok_res.status_code, 200)
                ok_body = json.loads(ok_res.text)
                self.assertTrue(ok_body["ok"])
                self.assertEqual(ok_body["result"], "replied")
                self.assertIn("微信回复已发送", ok_body["message"])
                self.assertEqual(len(sent_messages), 1)
                self.assertEqual(sent_messages[0][0], secret_reader)

                after_hist = json.loads(
                    _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr).text
                )
                self.assertIn("1/5", after_hist["reply"]["quota_badge"])
                self.assertTrue(
                    any(
                        it["role"] == "staff"
                        and it["status"] == "sent"
                        and "请携带校园卡或身份证件前往总服务台补办。" in it["content"]
                        for it in after_hist["items"]
                    )
                )

                # 7) Standard form POST without Accept: application/json keeps 303 redirect
                now[0] += 10
                redir_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=form_post_hdr,
                    body=urlencode({"reply_text": "也可先在微信公众号线上挂失。", "view": "inbox"}).encode("utf-8"),
                )
                self.assertEqual(redir_res.status_code, 303)
                self.assertIn("result=replied", redir_res.headers.get("location", ""))

                # 8) Exhaust remaining 3 replies -> 5/5 quota blocked
                for idx in range(3):
                    now[0] += 5
                    r_n = _req(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev.seq}/reply",
                        headers=json_post_hdr,
                        body=urlencode({"reply_text": f"补充说明 {idx + 1}"}).encode("utf-8"),
                    )
                    self.assertEqual(r_n.status_code, 200)

                exhausted_hist = json.loads(
                    _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr).text
                )
                self.assertTrue(exhausted_hist["reply"]["permitted"])
                self.assertFalse(exhausted_hist["reply"]["can_reply"])
                self.assertEqual(exhausted_hist["reply"]["quota_tone"], "urgent")
                self.assertIn("已达上限", exhausted_hist["reply"]["quota_badge"])
                self.assertIn("5/5", exhausted_hist["reply"]["quota_badge"])

                blocked_post = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "第6条应被拦截"}).encode("utf-8"),
                )
                self.assertEqual(blocked_post.status_code, 409)
                self.assertEqual(json.loads(blocked_post.text)["result"], "quota-blocked")

                # 9) Expired (>48h) quota formats as muted 已超48小时
                now[0] += 49 * 3600
                expired_fmt = format_inbox_history_payload(
                    store.get_inbox_message_history(ev.seq),  # type: ignore[arg-type]
                    can_reply=True,
                )
                self.assertFalse(expired_fmt["reply"]["can_reply"])
                self.assertEqual(expired_fmt["reply"]["quota_tone"], "muted")
                self.assertIn("已超48小时", expired_fmt["reply"]["quota_badge"])

                # 10) Node.js runtime verification of history modal reply composer
                node_bin = shutil.which("node")
                if node_bin:
                    harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const calls = [];
let historyStep = 0;
let postMode = 'ok';
function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    disabled: false,
    hidden: false,
    open: false,
    scrollTop: 0,
    scrollHeight: 420,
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
        if (sel === 'button[type="submit"]' && c.tagName === 'BUTTON' && c.getAttribute('type') === 'submit') return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll() { return []; },
    showModal() { el.open = true; },
    close() { el.open = false; el.dispatch('close', {}); },
    focus() { document.activeElement = el; },
    scrollIntoView() {},
  };
  return el;
}
const body = mkNode('body');
const ib = mkNode('div');
function mkTrig(seq) {
  const b = mkNode('button');
  b.setAttribute('data-inbox-history-seq', String(seq));
  b.closest = (sel) => (sel === 'button[data-inbox-history-seq]' ? b : null);
  ib.appendChild(b);
  return b;
}
const trigNoPerm = mkTrig(10);
const trigMessage = mkTrig(42);
const trigCanReply = mkTrig(42);
trigCanReply.setAttribute('data-history-reply', '');
const trigBlocked = mkTrig(99);
global.location = { href: 'https://dashboard.example/dashboard/librarian?view=inbox', search: '?view=inbox', assign() {} };
global.history = { replaceState() {} };
global.window = {
  addEventListener() {},
  fetch(url, opts) {
    calls.push({ url, method: (opts && opts.method) || 'GET', body: (opts && opts.body) || '' });
    if (opts && opts.method === 'POST') {
      if (postMode === 'offline') return Promise.reject(new Error('connection lost'));
      if (postMode === 'html') return Promise.resolve({ok:true, status:200, json:()=>Promise.reject(new SyntaxError())});
      if (postMode === 'empty') return Promise.resolve({ok:true, status:200, json:()=>Promise.resolve({})});
      if (postMode === 'fail') {
        return Promise.resolve({
          ok: false,
          status: 502,
          json: () => Promise.resolve({ ok: false, result: 'send-failed', message: '微信消息发送失败' }),
        });
      }
      historyStep = 1;
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, result: 'replied', message: '微信回复已发送。' }),
      });
    }
    if (url.includes('/10/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 10, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
          summary_text: '新话题 · 仅此 1 条历史记录', case: null,
          reply: { permitted: false, can_reply: false, action: '/dashboard/librarian/inbox/10/reply', can_draft_preset: false, quota_badge: '可回复 · 0/5', quota_tone: 'good', blocked_note: '' },
          items: [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '只读消息', time_short: '12-04 08:30', time_full: '2026-12-04 08:30', seq: 10, is_current: true, status: '' }],
        }),
      });
    }
    if (url.includes('/99/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 99, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
          summary_text: '新话题 · 仅此 1 条历史记录', case: null,
          reply: { permitted: true, can_reply: false, action: '/dashboard/librarian/inbox/99/reply', can_draft_preset: false, quota_badge: '已超48小时 · 2/5', quota_tone: 'muted', blocked_note: '已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。' },
          items: [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '超时消息', time_short: '12-01 08:30', time_full: '2026-12-01 08:30', seq: 99, is_current: true, status: '' }],
        }),
      });
    }
    const items = [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '请问几点闭馆？', time_short: '12-04 09:00', time_full: '2026-12-04 09:00', seq: 42, is_current: true, status: '' }];
    if (historyStep >= 1) {
      items.push({ role: 'staff', role_label: '馆员 (lib_replier)', sub_label: '人工回复', badge_tone: 'good', content: '晚上十点闭馆。', time_short: '12-04 09:01', time_full: '2026-12-04 09:01', seq: null, is_current: false, status: 'sent' });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: 42, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
        summary_text: '共 ' + items.length + ' 条记录', case: null,
        reply: { permitted: true, can_reply: true, action: '/dashboard/librarian/inbox/42/reply', can_draft_preset: true, quota_badge: '可回复 · 剩 47小时 · ' + historyStep + '/5', quota_tone: 'good', blocked_note: '' },
        items,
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
async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
function clickTrig(t) {
  ib.dispatch('click', { target: t, button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, preventDefault() {} });
}
(async () => {
  // Case A: viewer without reply permission -> composer stays hidden
  clickTrig(trigNoPerm);
  await flush();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const replyBox = dlg.querySelector('.inbox-history-reply');
  const noPermHidden = replyBox.hidden;
  const noPermHasForm = !!replyBox.querySelector('.inbox-history-reply-form');

  // Message preview and Reply open the same conversation. Reply focuses the composer.
  clickTrig(trigMessage);
  await flush();
  const messageUrl = calls[calls.length - 1].url;
  const messageAction = replyBox.querySelector('.inbox-history-reply-form').getAttribute('action');
  clickTrig(trigCanReply);
  await flush();
  const replyUrl = calls[calls.length - 1].url;
  const form1 = replyBox.querySelector('.inbox-history-reply-form');
  const ta1 = replyBox.querySelector('.inbox-history-reply-textarea');
  const replyFocused = document.activeElement === ta1;
  const placeholder = ta1 ? ta1.getAttribute('placeholder') : '';
  const formAction = form1 ? form1.getAttribute('action') : '';

  // Empty submit blocked client-side
  const beforeEmptyCalls = calls.length;
  ta1.value = '   ';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const emptyDidPost = calls.length !== beforeEmptyCalls;

  // Failed POST preserves draft and displays error
  postMode = 'fail';
  ta1.value = '晚上十点闭馆。';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const draftPreserved = ta1.value;
  const failStatus = replyBox.querySelector('.inbox-history-reply-status').textContent;

  const uncertain = [];
  for (postMode of ['offline', 'html', 'empty']) {
    form1.dispatch('submit', { preventDefault() {} });
    await flush();
    uncertain.push([ta1.value, replyBox.querySelector('.inbox-history-reply-status').textContent]);
  }

  // Successful POST refreshes history, adds staff bubble, scrolls to bottom, shows confirmation
  postMode = 'ok';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const histBody = dlg.querySelector('.inbox-history-body');
  const okStatus = replyBox.querySelector('.inbox-history-reply-status').textContent;
  const scrolledToBottom = histBody.scrollTop === histBody.scrollHeight;
  const renderedTexts = [];
  (function walk(n) {
    if (n.className && n.className.includes('inbox-history-item-body')) renderedTexts.push(n.textContent);
    (n.children || []).forEach(walk);
  })(histBody);

  // Case C: expired quota -> hides form, shows blocked note
  clickTrig(trigBlocked);
  await flush();
  const blockedHasForm = !!replyBox.querySelector('.inbox-history-reply-form');
  const blockedNote = replyBox.querySelector('.inbox-history-reply-blocked').textContent;

  console.log(JSON.stringify({
    noPermHidden,
    noPermHasForm,
    messageUrl,
    messageAction,
    replyUrl,
    replyFocused,
    placeholder,
    formAction,
    emptyDidPost,
    draftPreserved,
    failStatus,
    uncertain,
    okStatus,
    scrolledToBottom,
    renderedTexts,
    blockedHasForm,
    blockedNote,
    postCalls: calls.filter(c => c.method === 'POST'),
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
                    self.assertTrue(js_res["noPermHidden"])
                    self.assertFalse(js_res["noPermHasForm"])
                    self.assertEqual(js_res["messageUrl"], "/dashboard/librarian/inbox/42/history?scope=session")
                    self.assertEqual(js_res["replyUrl"], js_res["messageUrl"])
                    self.assertEqual(js_res["messageAction"], js_res["formAction"])
                    self.assertTrue(js_res["replyFocused"])
                    self.assertIn("最多 600 字", js_res["placeholder"])
                    self.assertNotIn("字节", js_res["placeholder"])
                    self.assertEqual(js_res["formAction"], "/dashboard/librarian/inbox/42/reply")
                    self.assertFalse(js_res["emptyDidPost"])
                    self.assertEqual(js_res["draftPreserved"], "晚上十点闭馆。")
                    self.assertIn("发送失败", js_res["failStatus"])
                    self.assertIn("微信回复已发送", js_res["okStatus"])
                    self.assertTrue(js_res["scrolledToBottom"])
                    self.assertEqual(js_res["renderedTexts"], ["请问几点闭馆？", "晚上十点闭馆。"])
                    self.assertFalse(js_res["blockedHasForm"])
                    self.assertIn("48 小时", js_res["blockedNote"])
                    for draft, message in js_res["uncertain"]:
                        self.assertEqual(draft, "晚上十点闭馆。")
                        self.assertIn("核对微信记录", message)
                    self.assertEqual(len(js_res["postCalls"]), 5)
                    self.assertIn("reply_text=", js_res["postCalls"][-1]["body"])
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
