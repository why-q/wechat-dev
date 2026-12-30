from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_CLOSE_CASE, PERM_VIEW_WORKBENCH
from frontend.dashboard_librarian_script import _LIBRARIAN_TABS_SCRIPT
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_inbox_history import format_inbox_history_payload
from frontend.dashboard_inbox import render_inbox
from support_backend.filters import classify_message


def _forms(html: str) -> list[tuple[str, str]]:
    return re.findall(r'<form\b[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html, re.S)


def _row(html: str, seq: int) -> str:
    match = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>.*?</li>', html, re.S)
    assert match is not None
    return match.group(0)


class InboxGroupUITests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1_800_000_059.5
        self.store = self.enterContext(SupportStore(
            root / "inbox.sqlite", merge_enabled=True, clock=lambda: self.now, retention_seconds=60,
        ))

    def ingest(self, msg_id: str, content: str, *, reader: str = "reader"):
        event = self.store.ingest_event(
            {
                "transport": "cloud", "msg_type": "text", "msg_id": msg_id,
                "from_user": reader, "to_user": "library", "content": content,
                "create_time": str(int(self.now)),
            },
            classify_message("text", content),
        )
        self.now += 1
        return event

    def test_group_row_has_original_messages_times_and_one_action_set(self) -> None:
        first = self.ingest("first", "哪里可以充电？<b>原文</b>")
        draft_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier2_short",
            trigger_ref_id=first.batch.batch_id, content="充电位置参考草稿",
            status="shadow", delivery_mode="shadow", now_epoch=self.now - 0.5,
        )
        latest = self.ingest("second", "自习区有插座吗？")
        standalone = self.ingest("single", "闭馆时间是几点？", reader="other-reader")
        self.assertEqual(first.batch.batch_id, latest.batch.batch_id)
        seqs = f"{first.seq},{latest.seq}"

        rendered = render_inbox(self.store, can_reply=True, can_ignore=True)
        group = _row(rendered, latest.seq)
        single = _row(rendered, standalone.seq)
        self.assertNotIn(f'id="inbox-{first.seq}"', rendered)
        self.assertIn('data-inbox-total="2"', rendered)
        self.assertIn(f'data-batch-seqs="{seqs}"', group)
        self.assertIn("2 条消息", group)
        self.assertLess(group.index("&lt;b&gt;原文&lt;/b&gt;"), group.index("自习区有插座吗？"))
        self.assertIn(f'data-inbox-history-seq="{first.seq}"', group)
        self.assertIn(f'data-inbox-history-seq="{latest.seq}"', group)
        self.assertIn("最后交流", group)
        received = re.findall(r'<time[^>]*datetime="([^"]+)" title="(?!最后交流)', group)
        self.assertEqual(len(set(received)), 2)
        self.assertEqual(group.count("data-history-reply"), 1)
        self.assertEqual(group.count("充电位置参考草稿"), 1)
        self.assertNotIn("data-batch-seqs", single)
        self.assertEqual(single.partition('<dialog')[0].count('<time class="inbox-time"'), 1)
        self.assertIn('<time class="inbox-time"', dict(_forms(single))[f'/dashboard/librarian/inbox/{standalone.seq}/to-staff'])
        self.assertNotIn('name="batch_seqs"', single)

        base = f"/dashboard/librarian/inbox/{latest.seq}"
        forms = _forms(group)
        self.assertCountEqual([path for path, _ in forms], [
            f"{base}/ignore", f"{base}/to-staff", f"{base}/shadow/{draft_id}/send",
        ])
        self.assertEqual(group.count('popovertarget="inbox-operations-'), 1)
        for path, body in forms:
            if path.endswith("/ignore"):
                self.assertRegex(body, r'name="session_version" value="[^\"]+"')
                self.assertNotIn('name="batch_seqs"', body)
                self.assertNotIn('name="ignore_version"', body)
                self.assertNotIn('name="confirm"', body)
            else:
                self.assertIn(f'name="batch_seqs" value="{seqs}"', body)
                self.assertNotIn('name="session_version"', body)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for history UI runtime test")
    def test_history_reply_uses_latest_batch_and_feedback_remains_per_message(self) -> None:
        older = self.ingest("older", "更早的问题")
        self.store.flush_batch(older.batch.batch_id)
        link_title, link_url = "图书馆借阅指南", "https://library.example/guide"
        link = self.store.ingest_event(
            {
                "transport": "cloud", "msg_type": "link", "msg_id": "old-link",
                "from_user": "reader", "to_user": "library", "content": link_title,
                "title": link_title, "url": link_url,
            },
            classify_message("link"),
        )
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="旧链接工单", source_event_seq=link.seq,
        )
        self.now += 1
        first = self.ingest("first", "哪里可以充电？")
        latest = self.ingest("second", "自习区有插座吗？")
        self.assertNotEqual(older.batch.batch_id, latest.batch.batch_id)
        single_older = self.ingest("older-single", "昨天开馆吗？", reader="other-reader")
        self.store.flush_batch(single_older.batch.batch_id)
        single = self.ingest("single", "几点闭馆？", reader="other-reader")
        self.assertNotEqual(single_older.batch.batch_id, single.batch.batch_id)
        self.store.ignore_inbox_event(single.seq, ignored_by="manager")
        rendered = render_inbox(self.store, can_reply=True, can_ignore=True)
        group = _row(rendered, latest.seq)
        batch_seqs = re.search(r'data-batch-seqs="([^\"]+)"', group).group(1)
        self.assertEqual(batch_seqs, f"{first.seq},{latest.seq}")
        self.assertRegex(group, rf'<button[^>]*data-inbox-history-seq="{latest.seq}"[^>]*>自习区有插座吗？</button>')
        self.assertRegex(_row(rendered, single.seq), rf'<button[^>]*data-inbox-history-seq="{single.seq}"[^>]*>几点闭馆？</button>')
        self.assertIn(f'data-inbox-history-seq="{link.seq}" data-session-case-link', group)
        self.assertNotIn(link_url, group)
        histories = {
            str(seq): format_inbox_history_payload(
                self.store.get_inbox_message_history(seq, include_actions=True, scope="session"),
                can_reply=True, can_ignore=True,
            )
            for seq in (link.seq, latest.seq, single.seq)
        }
        harness = r"""
const assert = require('node:assert/strict');
const {script, histories, batchSeqs, latest, first, older, single, singleOlder, link, linkTitle, linkUrl, caseId} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {};
    this.className = ''; this.textContent = ''; this.value = ''; this.parentNode = null;
    this.classList = {add() {}, remove() {}, toggle() {}, contains() {return false;}};
  }
  get firstChild() {return this.children[0] || null;}
  setAttribute(key, value) {this.attrs[key] = String(value);}
  getAttribute(key) {return this.attrs[key] ?? null;}
  hasAttribute(key) {return key in this.attrs;}
  removeAttribute(key) {delete this.attrs[key];}
  appendChild(child) {this.children.push(child); child.parentNode = this; return child;}
  removeChild(child) {this.children.splice(this.children.indexOf(child), 1); child.parentNode = null;}
  addEventListener(ev, fn) {(this.listeners[ev] ??= []).push(fn);}
  removeEventListener(ev, fn) {this.listeners[ev] = this.listeners[ev].filter(f => f !== fn);}
  get isConnected() {return body.contains(this);}
  remove() {this.parentNode?.removeChild(this);}
  dispatch(ev, data) {for (const fn of this.listeners[ev] || []) fn(data);}
  contains(node) {return node === this || this.children.some(c => c.contains(node));}
  matches(selector) {
    return selector.split(',').some(s => {
      if (/\s/.test(s)) return false;
      const tag = s.match(/^\w+/)?.[0];
      if (tag && tag.toUpperCase() !== this.tagName) return false;
      for (const [, cls] of s.matchAll(/\.([\w-]+)/g)) if (!this.className.split(' ').includes(cls)) return false;
      for (const [, key, value] of s.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)) {
        if (!this.hasAttribute(key) || (value !== undefined && this.getAttribute(key) !== value)) return false;
      }
      return true;
    });
  }
  closest(sel) {return this.matches(sel) ? this : this.parentNode?.closest(sel) || null;}
  querySelectorAll(sel) {return this.children.flatMap(c => [...(c.matches(sel) ? [c] : []), ...c.querySelectorAll(sel)]);}
  querySelector(sel) {return this.querySelectorAll(sel)[0] || null;}
  focus() {document.activeElement = this;}
  showModal() {this.open = true;}
  close() {this.open = false; this.dispatch('close', {});}
  scrollIntoView() {}
}
const body = new El('body'), inbox = body.appendChild(new El('div'));
inbox.id = 'inbox';
function row(seq, batch) {
  const li = inbox.appendChild(new El('li'));
  li.className = 'case-row case-row--compact'; li.setAttribute('data-inbox-seq', seq);
  li.setAttribute('data-session-batch-seq', seq);
  if (batch) li.setAttribute('data-batch-seqs', batch);
  return li;
}
function historyTrigger(row, seq) {
  const button = row.appendChild(new El('button'));
  button.setAttribute('data-inbox-history-seq', seq);
  return button;
}
const group = row(latest, batchSeqs);
const latestMessage = historyTrigger(group, latest);
const reply = historyTrigger(group, latest);
reply.setAttribute('data-history-reply', '');
const caseLink = historyTrigger(group, link);
caseLink.setAttribute('data-session-case-link', '');
const standaloneMessage = historyTrigger(row(single), single);
let tick, updates = [];
const posts = [];
global.document = {
  body, hidden: false, addEventListener() {}, contains: n => body.contains(n),
  createElement: tag => new El(tag), createTextNode: text => Object.assign(new El('text'), {textContent: text}),
  getElementById: id => id === 'inbox' ? inbox : body.children.find(c => c.id === id) || null,
  querySelector() {return null;}, querySelectorAll() {return [];},
};
global.location = {href: 'https://dashboard.example/dashboard/librarian', search: '', hash: '', assign() {}};
global.history = {replaceState() {}};
global.window = {
  addEventListener() {}, DOMParser: function() {},
  fetch(url, options) {
    if (options.method === 'POST') {
      posts.push({url, fields: Object.fromEntries(new URLSearchParams(options.body))});
      return Promise.resolve({ok: false, status: 400, json: () => Promise.resolve({ok: false, message: '未发送'})});
    }
    if (url.includes('/reply-updates?')) {
      const after = Number(new URL(url, location.href).searchParams.get('after_seq'));
      const items = updates.filter(item => item.seq > after);
      return Promise.resolve({ok: true, status: items.length ? 200 : 204, json: async () => ({anchor: latest, items})});
    }
    const historyUrl = new URL(url, location.href);
    assert.equal(historyUrl.search, '?scope=session');
    const seq = historyUrl.pathname.split('/').at(-2);
    return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(histories[seq])});
  },
};
global.fetch = window.fetch;
global.DOMParser = window.DOMParser;
global.setTimeout = (fn, delay) => {if (delay === 2000) tick = fn; return 1;}; global.clearTimeout = () => {};
eval(script);
const flush = async () => {for (let i = 0; i < 12; i++) await Promise.resolve();};
async function open(trigger) {
  inbox.dispatch('click', {target: trigger, button: 0, preventDefault() {}});
  await flush();
  return document.getElementById('inbox-history-dialog');
}
async function submit(dlg) {
  const form = dlg.querySelector('.inbox-history-reply-form');
  form.querySelector('.inbox-history-reply-textarea').value = '回复读者';
  form.dispatch('submit', {preventDefault() {}});
  await flush();
}
function assertFeedbackActions(dlg, seqs) {
  const actions = dlg.querySelectorAll('.inbox-history-actions').flatMap(w => w.querySelectorAll('form'));
  assert.deepEqual(actions.map(f => f.getAttribute('action')), seqs.map(seq => `/dashboard/librarian/inbox/${seq}/to-feedback`));
  for (const f of actions) {
    assert.equal(f.querySelector('input[name="batch_seqs"]'), null);
    assert.equal(f.querySelector('input[name="history_single"]'), null);
    assert.equal(f.querySelector('input[name="session_version"]'), null);
  }
}
(async () => {
  let dlg = await open(latestMessage);
  const originalBodies = ['更早的问题', linkTitle, '哪里可以充电？', '自习区有插座吗？'];
  assert.deepEqual(dlg.querySelectorAll('.inbox-history-item-body').map(el => el.textContent), originalBodies);
  assert.equal(dlg.querySelector('li.is-current').querySelector('.inbox-history-item-body').textContent, '自习区有插座吗？');
  assert.equal(dlg.querySelector('a.msg-link-card').getAttribute('href'), linkUrl);
  assertFeedbackActions(dlg, [older, first, latest]);
  await submit(dlg);
  assert.equal(posts[0].url, `/dashboard/librarian/inbox/${latest}/reply`);
  assert.equal(posts[0].fields.batch_seqs, batchSeqs);
  assert.equal(posts[0].fields.reader_event_snapshot, String(latest));
  dlg.querySelector('.inbox-history-close').dispatch('click', {});
  dlg = await open(caseLink);
  assert.match(dlg.querySelector('.inbox-history-foot-note').textContent, new RegExp(`^关联工单 #${caseId} ·`));
  assertFeedbackActions(dlg, [older, first, latest]);
  await submit(dlg);
  assert.equal(posts[1].url, `/dashboard/librarian/inbox/${latest}/reply`);
  assert.equal(posts[1].fields.batch_seqs, batchSeqs);
  assert.equal(posts[1].fields.reader_event_snapshot, String(latest));
  dlg.querySelector('.inbox-history-close').dispatch('click', {});
  dlg = await open(standaloneMessage);
  assertFeedbackActions(dlg, [singleOlder, single]);
  await submit(dlg);
  assert.equal(posts[2].url, `/dashboard/librarian/inbox/${single}/reply`);
  assert.equal(posts[2].fields.batch_seqs, undefined);
  assert.equal(posts[2].fields.reader_event_snapshot, String(single));
  dlg.querySelector('.inbox-history-close').dispatch('click', {});
  dlg = await open(reply);
  const text = dlg.querySelector('textarea');
  assert.equal(document.activeElement, text);
  text.value = '输入中的回复';
  updates = [{role: 'reader', seq: 30, content: '手机呢？'}, {role: 'reader', seq: 31, content: '校外可以吗？'}];
  await tick(); await tick();
  assert.equal(dlg.querySelector('textarea'), text);
  assert.equal(document.activeElement, text);
  assert.equal(text.value, '输入中的回复');
  assert.deepEqual(dlg.querySelectorAll('.inbox-history-item-body').map(el => el.textContent), [...originalBodies, '手机呢？', '校外可以吗？']);
  updates.push({role: 'reader', seq: 32, content: '还有一个问题'});
  await submit(dlg);
  assert.equal(posts[3].fields.reader_event_snapshot, '31');
  await tick(); await submit(dlg);
  assert.equal(posts[4].fields.reader_event_snapshot, '32');
  assert.equal(posts[4].fields.batch_seqs, batchSeqs);
})().catch(err => {console.error(err); process.exitCode = 1;});
"""
        subprocess.run(
            [shutil.which("node"), "-e", harness],
            input=json.dumps({
                "script": _LIBRARIAN_TABS_SCRIPT, "histories": histories, "batchSeqs": batch_seqs,
                "latest": latest.seq, "first": first.seq, "older": older.seq,
                "single": single.seq, "singleOlder": single_older.seq,
                "link": link.seq, "linkTitle": link_title, "linkUrl": link_url, "caseId": case.case_id,
            }),
            text=True, capture_output=True, check=True, timeout=10,
        )

    def test_partial_reply_does_not_hide_unanswered_member(self) -> None:
        first = self.ingest("first", "哪里可以充电？")
        latest = self.ingest("second", "自习区有插座吗？")
        self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="staff_feedback_receipt",
            trigger_ref_id=first.seq, content="已收录意见反馈", status="sent",
            delivery_mode="direct_https",
        )
        rendered = render_inbox(self.store, inbox_filter="hide_replied")
        group = _row(rendered, latest.seq)
        self.assertIn("未回复", group)
        self.assertNotIn("部分已处理", group)
        self.assertIn('data-handled="0"', group)
        self.assertIn("自习区有插座吗？", group)
        self.assertEqual(group.count("已收录意见反馈"), 1)

    def test_expired_original_has_no_history_actions(self) -> None:
        first = self.ingest("first", "哪里可以充电？")
        latest = self.ingest("second", "自习区有插座吗？")
        self.now += 58.5
        payload = format_inbox_history_payload(
            self.store.get_inbox_message_history(latest.seq, include_actions=True), can_ignore=True,
        )
        items = {item["seq"]: item for item in payload["items"]}
        self.assertIn(first.seq, items)
        self.assertNotIn("inbox_action", items[first.seq])
        self.assertIn("inbox_action", items[latest.seq])

    def test_history_actions_are_event_scoped_and_hidden_for_linked_emergency(self) -> None:
        first = self.ingest("first", "哪里可以充电？")
        latest = self.ingest("second", "自习区有插座吗？")
        pipeline = SupportPipeline(self.store, auto_reply_enabled=False)
        app = FastAPI()
        app.include_router(create_dashboard_router(
            admin_password="admin-test-password", librarian_password="",
            public_origin="https://dashboard.example",
        ))
        app.state.support_pipeline = pipeline
        self.store.create_dashboard_user(
            username="viewer", password="viewer-test-password", display_name="阅览馆员", role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,), department="circulation",
        )
        self.store.create_dashboard_user(
            username="manager", password="manager-test-password", display_name="流通馆员", role="librarian",
            permissions=(PERM_VIEW_WORKBENCH, PERM_CLOSE_CASE), department="circulation",
        )
        self.store.create_dashboard_user(
            username="other", password="other-test-password", display_name="其他馆员", role="librarian",
            permissions=(PERM_VIEW_WORKBENCH, PERM_CLOSE_CASE), department="",
        )
        client = self.enterContext(TestClient(app, base_url="https://dashboard.example"))
        path = f"/dashboard/librarian/inbox/{latest.seq}/history?scope=session"

        def items(username: str) -> list[dict]:
            response = client.get(path, auth=(username, f"{username}-test-password"))
            self.assertEqual(response.status_code, 200)
            return response.json()["items"]

        authorized = items("manager")
        self.assertEqual([item["seq"] for item in authorized], [first.seq, latest.seq])
        self.assertTrue(all(item["inbox_action"] == {"can_ignore": True, "ignored": False, "can_feedback": True} for item in authorized))
        self.assertTrue(all("inbox_action" not in item for item in items("viewer")))
        self.assertTrue(all(item["inbox_action"] == {"can_ignore": False, "ignored": False, "can_feedback": True} for item in items("other")))

        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", summary="紧急工单", latest_message="紧急工单",
            source_batch_id=first.batch.batch_id, source_event_seq=first.seq, case_kind="emergency",
        )
        self.assertTrue(all("inbox_action" not in item for item in items("manager")))
        group = _row(render_inbox(self.store, can_ignore=True), latest.seq)
        ignore_form = dict(_forms(group))[f"/dashboard/librarian/inbox/{latest.seq}/ignore"]
        self.assertNotIn('name="batch_seqs"', ignore_form)
        self.assertNotIn('name="ignore_version"', ignore_form)
        self.assertRegex(ignore_form, r'name="session_version" value="[^"]+"')
        self.assertIn('name="confirm" value="yes" required', ignore_form)
        self.assertIn("确认非紧急求助，无需回复", ignore_form)
        version = re.search(r'name="session_version" value="([^"]+)"', ignore_form).group(1)
        unconfirmed = client.post(
            f"/dashboard/librarian/inbox/{latest.seq}/ignore",
            data={"session_version": version},
            auth=("manager", "manager-test-password"),
            headers={"origin": "https://dashboard.example", "sec-fetch-site": "same-origin"},
            follow_redirects=False,
        )
        self.assertEqual(unconfirmed.status_code, 303)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "open")
