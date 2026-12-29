from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from support_backend.dashboard import _LIBRARIAN_SCRIPT_SHA256, _LIBRARIAN_TABS_SCRIPT

if __package__:
    from tests._multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
    )
else:
    from _multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
    )

class LibrarianMultimodalScriptTests(_BaseMultimodalRouteTestCase):
    def test_librarian_script_csp_syntax_and_multimodal_interactions(self) -> None:
        # 1) Verify CSP header embeds exact SHA-256 of _LIBRARIAN_TABS_SCRIPT
        resp = self.client.request("GET", "/dashboard/librarian", headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"'sha256-{_LIBRARIAN_SCRIPT_SHA256}'", resp.headers["content-security-policy"])
        self.assertIn("img-src 'self' data:", resp.headers["content-security-policy"])

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")

        # 2) Syntax check via `node --check`
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(_LIBRARIAN_TABS_SCRIPT)
            js_path = tf.name
        try:
            subprocess.run([node_bin, "--check", js_path], check=True, capture_output=True, text=True, timeout=10)
        finally:
            os.unlink(js_path)

        # 3) Full runtime test of lightbox, history link/image rendering, dual-quota 2-credit warning, paste & FormData
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const postCalls = [];
const docListeners = {};

function matchesSimple(el, sel) {
  sel = sel.trim();
  if (!sel) return false;
  if (sel === '[data-media-full]') return el.hasAttribute('data-media-full');
  if (sel === 'form.reply-form') return el.tagName === 'FORM' && el.className.split(/\s+/).includes('reply-form');
  if (sel === 'img') return el.tagName === 'IMG';
  if (sel === 'textarea[name="reply_text"]') return el.tagName === 'TEXTAREA' && el.getAttribute('name') === 'reply_text';
  if (sel === 'input[type="file"][name="reply_image"]') return el.tagName === 'INPUT' && el.getAttribute('type') === 'file' && el.getAttribute('name') === 'reply_image';
  if (sel === 'input[type="file"]') return el.tagName === 'INPUT' && el.getAttribute('type') === 'file';
  if (sel === 'button[type="submit"]') return el.tagName === 'BUTTON' && el.getAttribute('type') === 'submit';
  if (sel === 'button[data-inbox-history-seq]') return el.tagName === 'BUTTON' && el.hasAttribute('data-inbox-history-seq');
  if (sel.startsWith('.')) return el.className.split(/\s+/).includes(sel.slice(1));
  return false;
}

function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    src: '',
    href: '',
    files: [],
    disabled: false,
    hidden: false,
    open: false,
    scrollTop: 0,
    scrollHeight: 300,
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
    closest(sel) {
      for (const part of String(sel).split(',')) {
        const p = part.trim();
        let cur = el;
        if (p.includes(' ')) {
          const [ancSel, leafSel] = p.split(/\s+/);
          if (matchesSimple(el, leafSel)) {
            let a = el.parentNode;
            while (a) {
              if (matchesSimple(a, ancSel)) return el;
              a = a.parentNode;
            }
          }
          continue;
        }
        while (cur) {
          if (matchesSimple(cur, p)) return cur;
          cur = cur.parentNode;
        }
      }
      return null;
    },
    querySelector(sel) {
      for (const c of el.children) {
        if (matchesSimple(c, sel)) return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll(sel) {
      const out = [];
      (function walk(n) {
        for (const c of n.children) {
          if (matchesSimple(c, sel)) out.push(c);
          walk(c);
        }
      })(el);
      return out;
    },
    showModal() { el.open = true; },
    close() { el.open = false; el.dispatch('close', {}); },
    focus() {},
    scrollIntoView() {},
  };
  return el;
}

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v, name) { this.entries.push([k, v && v.name ? { name: name || v.name, type: v.type } : String(v)]); }
}
class FakeFileReader {
  readAsDataURL(file) {
    this.result = 'data:image/png;base64,iVBORw0KGgo=';
    if (typeof this.onload === 'function') this.onload();
  }
}
class FakeDataTransfer {
  constructor() {
    this._list = [];
    this.items = { add: (f) => this._list.push(f) };
  }
  get files() { return this._list; }
}

const body = mkNode('body');
const ib = mkNode('div');
const trigRem2 = mkNode('button');
trigRem2.setAttribute('data-inbox-history-seq', '50');
ib.appendChild(trigRem2);
const trigRem1 = mkNode('button');
trigRem1.setAttribute('data-inbox-history-seq', '51');
ib.appendChild(trigRem1);

// Build an inline .reply-form with data-remaining-quota="1"
const inlineForm = mkNode('form');
inlineForm.className = 'reply-form';
inlineForm.setAttribute('data-remaining-quota', '1');
const inlineTa = mkNode('textarea');
inlineTa.setAttribute('name', 'reply_text');
const inlineFile = mkNode('input');
inlineFile.setAttribute('type', 'file');
inlineFile.setAttribute('name', 'reply_image');
const inlinePrev = mkNode('span');
inlinePrev.className = 'reply-media-preview';
inlinePrev.hidden = true;
const inlinePrevImg = mkNode('img');
const inlinePrevName = mkNode('span');
inlinePrevName.className = 'reply-media-preview-name';
const inlineClear = mkNode('button');
inlineClear.className = 'reply-media-clear';
inlinePrev.appendChild(inlinePrevImg);
inlinePrev.appendChild(inlinePrevName);
inlinePrev.appendChild(inlineClear);
const inlineCost = mkNode('span');
inlineCost.className = 'reply-quota-cost';
inlineCost.hidden = true;
const inlineBtn = mkNode('button');
inlineBtn.setAttribute('type', 'submit');
inlineForm.appendChild(inlineTa);
inlineForm.appendChild(inlineFile);
inlineForm.appendChild(inlinePrev);
inlineForm.appendChild(inlineCost);
inlineForm.appendChild(inlineBtn);
body.appendChild(inlineForm);

global.location = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.history = { replaceState() {} };
global.window = {
  FormData: FakeFormData,
  FileReader: FakeFileReader,
  DataTransfer: FakeDataTransfer,
  addEventListener() {},
  fetch(url, opts) {
    if (opts && opts.method === 'POST') {
      postCalls.push({
        url,
        headers: opts.headers || {},
        isFormData: opts.body instanceof FakeFormData,
        entries: opts.body instanceof FakeFormData ? opts.body.entries : null,
        rawBody: typeof opts.body === 'string' ? opts.body : null,
      });
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, result: 'replied', message: '微信回复已发送。' }),
      });
    }
    const isRem1 = url.includes('/51/history');
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: isRem1 ? 51 : 50,
        topic_kind: 'single',
        topic_label: '新话题',
        is_new_topic: true,
        summary_text: '共 2 条记录',
        case: null,
        reply: {
          permitted: true,
          can_reply: true,
          action: '/dashboard/librarian/inbox/' + (isRem1 ? '51' : '50') + '/reply',
          can_draft_preset: true,
          remaining_quota: isRem1 ? 1 : 2,
          quota_badge: isRem1 ? '可回复 · 4/5' : '可回复 · 3/5',
          quota_tone: 'good',
          blocked_note: '',
        },
        items: [
          {
            role: 'reader', role_label: '读者', sub_label: '链接消息', badge_tone: 'special',
            content: '借阅指南', time_short: '12-05 10:00', time_full: '2026-12-05 10:00',
            seq: 50, is_current: true, status: '',
            link_meta: { url: 'https://lib.example.edu/guide', title: '图书馆借阅指南', description: '新生借阅规则说明' },
          },
          {
            role: 'reader', role_label: '读者', sub_label: '图片消息', badge_tone: 'special',
            content: '[图片消息]', time_short: '12-05 10:01', time_full: '2026-12-05 10:01',
            seq: 51, is_current: false, status: '',
            attachment: { attachment_id: 7, url: '/dashboard/media/7', mime_type: 'image/gif', fetch_status: 'ready', is_gif: true },
          },
          {
            role: 'reader', role_label: '读者', sub_label: '图片消息', badge_tone: 'special',
            content: '[图片消息]', time_short: '12-05 10:02', time_full: '2026-12-05 10:02',
            seq: 52, is_current: false, status: '',
            attachment: { attachment_id: 8, url: '/dashboard/media/8', mime_type: 'image/png', fetch_status: 'pending', is_gif: false },
          },
        ],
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
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  dispatchDoc(ev, e) { (docListeners[ev] || []).forEach(fn => fn(e)); },
  contains(n) { return body.contains(n) || ib.contains(n); },
  createElement(tag) { return mkNode(tag); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    return body.children.find(c => c.id === id) || null;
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
  // 1) Open history with remaining_quota = 2 -> renders link card, GIF thumb, pending pill
  clickTrig(trigRem2);
  await flush();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const linkCard = dlg.querySelector('.msg-link-card');
  const thumbBtn = dlg.querySelector('.media-thumb-btn');
  const specialBadge = dlg.querySelector('.special');
  const gifTag = dlg.querySelector('.media-gif-tag');
  const pendingPill = dlg.querySelector('.media-status-pill');

  // 2) Lightbox opens on valid /dashboard/media/7 click & closes on Escape
  document.dispatchDoc('click', { target: thumbBtn, preventDefault() {}, stopPropagation() {} });
  const lb = body.children.find(c => c.id === 'media-lightbox-dialog');
  const lbOpenAfterClick = !!(lb && lb.open);
  const lbSrc = lb && lb.querySelector('.media-lightbox-img') ? lb.querySelector('.media-lightbox-img').getAttribute('src') : '';
  document.dispatchDoc('keydown', { key: 'Escape' });
  const lbOpenAfterEsc = !!(lb && lb.open);

  // Refuses unsafe non-/dashboard/media/ URL
  const evilBtn = mkNode('button');
  evilBtn.setAttribute('data-media-full', 'https://evil.example/a.png');
  document.dispatchDoc('click', { target: evilBtn, preventDefault() {}, stopPropagation() {} });
  const lbOpenAfterEvil = !!(lb && lb.open);

  // 3) History composer multi-image + dual-quota (remaining=2): paste 2 PNGs + type text -> blocked (cost 3 > 2), remove 1 chip -> cost 2 allowed, submits FormData
  const replyBox = dlg.querySelector('.inbox-history-reply');
  const fm2 = replyBox.querySelector('.inbox-history-reply-form');
  const ta2 = replyBox.querySelector('.inbox-history-reply-textarea');
  const cost2 = replyBox.querySelector('.reply-quota-cost');
  const send2 = replyBox.querySelector('button[type="submit"]');
  const fakePng = { name: 'shot.png', type: 'image/png', size: 2048 };
  const fakeJpg = { name: 'step2.jpg', type: 'image/jpeg', size: 3072 };
  ta2.dispatch('paste', {
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakePng }] },
  });
  ta2.dispatch('paste', {
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/jpeg', getAsFile: () => fakeJpg }] },
  });
  ta2.value = '请查看附图';
  ta2.dispatch('input', {});
  const rem2TripleBlockedText = cost2.textContent;
  const rem2TripleDisabled = send2.disabled;
  // Remove 2nd chip -> cost drops from 3 to 2 (fits remaining=2)
  const rmButtons = replyBox.querySelectorAll('.reply-media-chip-remove');
  const rem2ChipCountBeforeRemove = rmButtons.length;
  const prevWrap2 = replyBox.querySelector('.reply-media-preview');
  prevWrap2.dispatch('click', { target: rmButtons[1] });
  const rem2DualText = cost2.textContent;
  const rem2DualCls = cost2.className;
  const rem2SendDisabled = send2.disabled;
  fm2.dispatch('submit', { preventDefault() {} });
  await flush();

  // 4) History composer with remaining_quota = 1: text + image blocks submit; pure image succeeds via FormData
  clickTrig(trigRem1);
  await flush();
  const fm1 = replyBox.querySelector('.inbox-history-reply-form');
  const ta1 = replyBox.querySelector('.inbox-history-reply-textarea');
  const cost1 = replyBox.querySelector('.reply-quota-cost');
  const send1 = replyBox.querySelector('button[type="submit"]');
  ta1.dispatch('paste', {
    preventDefault() {},
    clipboardData: { files: [fakePng] },
  });
  ta1.value = '再发一句';
  ta1.dispatch('input', {});
  const rem1BlockedText = cost1.textContent;
  const rem1BlockedCls = cost1.className;
  const rem1BlockedDisabled = send1.disabled;

  // Clear text -> pure image is allowed and submits via FormData
  ta1.value = '';
  ta1.dispatch('input', {});
  const rem1PureImgDisabled = send1.disabled;
  const rem1PureImgCostHidden = cost1.hidden;
  fm1.dispatch('submit', { preventDefault() {} });
  await flush();

  // 5) Inline .reply-form (data-remaining-quota="1"): paste + text -> blocked; textarea blur change must NOT duplicate images; clear -> restored; sequential picks work; empty submit prevented
  document.dispatchDoc('paste', {
    target: inlineTa,
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakePng }] },
  });
  inlineTa.value = '内联回复文字';
  document.dispatchDoc('input', { target: inlineTa });
  // Textarea blur dispatches a bubbling 'change' event inside form.reply-form; must be ignored by file-input change handler
  document.dispatchDoc('change', { target: inlineTa });
  document.dispatchDoc('change', { target: inlineTa });
  const inlineCountAfterTaChange = (inlineForm._replyImages || []).length;
  const inlineFileCountAfterTaChange = (inlineFile.files || []).length;
  const inlineBlockedText = inlineCost.textContent;
  const inlineBlockedDisabled = inlineBtn.disabled;
  const inlinePreviewDataUri = inlinePrevImg.getAttribute('src') || '';

  // Click clear button -> clears file and unblocks
  inlineFile.files = [];
  document.dispatchDoc('click', { target: inlineClear });
  const inlineAfterClearHidden = inlineCost.hidden;
  const inlineAfterClearDisabled = inlineBtn.disabled;

  // Sequential file picker 'change' events on inlineFile accumulate properly while textarea 'change' is ignored
  inlineFile.files = [fakePng];
  document.dispatchDoc('change', { target: inlineFile });
  document.dispatchDoc('change', { target: inlineTa });
  const inlineCountAfterFirstPick = (inlineForm._replyImages || []).length;
  const inlineFilesAfterFirstPick = (inlineFile.files || []).length;
  inlineFile.files = [fakeJpg];
  document.dispatchDoc('change', { target: inlineFile });
  const inlineCountAfterSecondPick = (inlineForm._replyImages || []).length;
  const inlineFilesAfterSecondPick = (inlineFile.files || []).length;

  // Clear before empty submit check
  inlineFile.files = [];
  document.dispatchDoc('click', { target: inlineClear });

  // Empty submit prevented
  inlineTa.value = '';
  let emptyPrevented = false;
  document.dispatchDoc('submit', { target: inlineForm, preventDefault() { emptyPrevented = true; } });

  console.log(JSON.stringify({
    specialBadgeClass: specialBadge ? specialBadge.className : '',
    linkHref: linkCard ? linkCard.getAttribute('href') : '',
    linkRel: linkCard ? linkCard.getAttribute('rel') : '',
    gifText: gifTag ? gifTag.textContent : '',
    pendingText: pendingPill ? pendingPill.textContent : '',
    lbOpenAfterClick,
    lbSrc,
    lbOpenAfterEsc,
    lbOpenAfterEvil,
    rem2TripleBlockedText,
    rem2TripleDisabled,
    rem2ChipCountBeforeRemove,
    rem2DualText,
    rem2DualCls,
    rem2SendDisabled,
    rem1BlockedText,
    rem1BlockedCls,
    rem1BlockedDisabled,
    rem1PureImgDisabled,
    rem1PureImgCostHidden,
    inlineCountAfterTaChange,
    inlineFileCountAfterTaChange,
    inlineBlockedText,
    inlineBlockedDisabled,
    inlinePreviewDataUri,
    inlineAfterClearHidden,
    inlineAfterClearDisabled,
    inlineCountAfterFirstPick,
    inlineFilesAfterFirstPick,
    inlineCountAfterSecondPick,
    inlineFilesAfterSecondPick,
    emptyPrevented,
    postCalls,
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
        res = json.loads(out)
        self.assertEqual(res["specialBadgeClass"], "badge special")
        self.assertEqual(res["linkHref"], "https://lib.example.edu/guide")
        self.assertEqual(res["linkRel"], "noopener noreferrer")
        self.assertEqual(res["gifText"], "GIF")
        self.assertEqual(res["pendingText"], "图片加载中…")
        self.assertTrue(res["lbOpenAfterClick"])
        self.assertEqual(res["lbSrc"], "/dashboard/media/7")
        self.assertFalse(res["lbOpenAfterEsc"])
        self.assertFalse(res["lbOpenAfterEvil"])
        self.assertIn("fileInput.hidden=true;", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("var composer=mkEl('div','reply-composer');", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("本次将消耗 3 条额度", res["rem2TripleBlockedText"])
        self.assertTrue(res["rem2TripleDisabled"])
        self.assertEqual(res["rem2ChipCountBeforeRemove"], 2)
        self.assertEqual(res["rem2DualText"], "本次将消耗 2 条额度")
        self.assertIn("is-dual", res["rem2DualCls"])
        self.assertFalse(res["rem2SendDisabled"])
        self.assertIn("本次将消耗 2 条额度", res["rem1BlockedText"])
        self.assertIn("当前仅剩 1 条", res["rem1BlockedText"])
        self.assertIn("is-blocked", res["rem1BlockedCls"])
        self.assertTrue(res["rem1BlockedDisabled"])
        self.assertFalse(res["rem1PureImgDisabled"])
        self.assertTrue(res["rem1PureImgCostHidden"])
        self.assertEqual(res["inlineCountAfterTaChange"], 1)
        self.assertEqual(res["inlineFileCountAfterTaChange"], 1)
        self.assertIn("本次将消耗 2 条额度", res["inlineBlockedText"])
        self.assertTrue(res["inlineBlockedDisabled"])
        self.assertTrue(res["inlinePreviewDataUri"].startswith("data:image/png;base64,"))
        self.assertTrue(res["inlineAfterClearHidden"])
        self.assertFalse(res["inlineAfterClearDisabled"])
        self.assertEqual(res["inlineCountAfterFirstPick"], 1)
        self.assertEqual(res["inlineFilesAfterFirstPick"], 1)
        self.assertEqual(res["inlineCountAfterSecondPick"], 2)
        self.assertEqual(res["inlineFilesAfterSecondPick"], 2)
        self.assertTrue(res["emptyPrevented"])
        self.assertEqual(len(res["postCalls"]), 2)
        self.assertTrue(res["postCalls"][0]["isFormData"])
        self.assertNotIn("Content-Type", res["postCalls"][0]["headers"])
        keys_0 = [k for k, _ in res["postCalls"][0]["entries"]]
        self.assertIn("reply_text", keys_0)
        self.assertIn("reply_image", keys_0)
        self.assertTrue(res["postCalls"][1]["isFormData"])
        keys_1 = [k for k, _ in res["postCalls"][1]["entries"]]
        self.assertNotIn("reply_text", keys_1)
        self.assertIn("reply_image", keys_1)

if __name__ == "__main__":
    unittest.main()
