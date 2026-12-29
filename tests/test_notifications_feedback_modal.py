from __future__ import annotations

import json
import unittest
from support_backend.notifications import NOTICE_TOAST_SCRIPT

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

class NotificationRouteAndCSPTestsFeedbackModal(_NotificationRouteAndCSPTestsSupport):
    def test_feedback_modal_loading_progress_and_form_interception_in_node(self):
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute NOTICE_TOAST_SCRIPT loading test")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function mkEl(tag) {
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    href: '',
    disabled: false,
    style: {},
    hidden: false,
    open: false,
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
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    hasAttribute(k) { return k in attrs; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, payload) {
      const evt = Object.assign({ target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
      (listeners[ev] || []).forEach((fn) => fn(evt));
      return evt;
    },
    showModal() { this.open = true; this.setAttribute('open', ''); },
    close() { this.open = false; this.removeAttribute('open'); },
    focus() {},
    click() { el.clicked = true; },
    classList: {
      contains(cls) { return el.className.split(/\s+/).includes(cls); },
    },
  };
  return el;
}

const body = mkEl('body');
const winListeners = {};
const timeouts = [];
const intervals = [];
const allForms = [];
let nowMs = 1000;
const origDateNow = Date.now;
Date.now = () => nowMs;

const downloaded = [];
global.setTimeout = (fn, ms) => { const id = timeouts.length + 1; timeouts.push({ id, fn, ms, cleared: false }); return id; };
global.clearTimeout = (id) => { const t = timeouts.find((x) => x.id === id); if (t) t.cleared = true; };
global.setInterval = (fn, ms) => { const id = intervals.length + 1; intervals.push({ id, fn, ms, cleared: false }); return id; };
global.clearInterval = (id) => { const t = intervals.find((x) => x.id === id); if (t) t.cleared = true; };
global.location = { href: 'https://dashboard.example/dashboard/presets?tab=draft', pathname: '/dashboard/presets' };
global.history = { state: null, replaceState() {} };

let nextFetchResponse = null;
global.window = {
  URL: {
    createObjectURL(blob) { return 'blob:mock-1'; },
    revokeObjectURL() {},
  },
  Blob: function MockBlob() {},
  FormData: function MockFormData() {
    this.forEach = (cb) => cb('yes', 'include_media');
  },
  URLSearchParams: URLSearchParams,
  fetch(url, opts) { return Promise.resolve(nextFetchResponse); },
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
};
global.document = {
  body,
  documentElement: body,
  activeElement: null,
  getElementById(id) {
    if (id === 'main-content') return { querySelectorAll() { return []; } };
    if (id === 'dashboard-feedback-dialog') return body.children.find((c) => c.id === id) || null;
    return null;
  },
  querySelectorAll(sel) {
    if (sel.includes('data-feedback-submitting')) {
      return allForms.filter((f) => f.getAttribute('data-feedback-submitting') === '1');
    }
    return [];
  },
  createElement(tag) {
    const el = mkEl(tag);
    if (tag === 'a') {
      el.click = () => downloaded.push({ href: el.href, download: el.getAttribute('download') });
    }
    return el;
  },
  createElementNS(ns, tag) { return mkEl(tag); },
  addEventListener() {},
};

eval(scriptSrc);

function dispatchWin(ev, payload) {
  const evt = Object.assign({ defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, payload || {});
  (winListeners[ev] || []).forEach((fn) => fn(evt));
  return evt;
}

// 1) Slow submit (AI 终审并发布生效) opens loading modal immediately, blocks cancel & duplicate submit, does NOT disable submitter
const slowForm = mkEl('form');
slowForm.setAttribute('method', 'post');
slowForm.setAttribute('action', '/dashboard/presets/drafts/5/save');
allForms.push(slowForm);
const publishBtn = mkEl('button');
publishBtn.textContent = 'AI 终审并发布生效';
publishBtn.setAttribute('data-pending-immediate', '1');
publishBtn.setAttribute('data-pending-title', '正在进行 AI 终审并发布');
publishBtn.setAttribute('data-pending-desc', '正在调用 AI 审核模型校验，请耐心等待。');
publishBtn.form = slowForm;

const ev1 = dispatchWin('submit', { target: slowForm, submitter: publishBtn });
const dlg = body.children.find((c) => c.id === 'dashboard-feedback-dialog');
const shell = dlg.children[0];
const head = shell.children[0];
const dBody = shell.children[1];
const foot = shell.children[2];

// Advance clock 2.5s and tick interval
nowMs = 3500;
intervals[intervals.length - 1].fn();
const elapsedText25 = head.children[1].children[1].textContent;

// Try Escape cancel while loading -> must be prevented & stay open
const cancelEv = dlg.trigger('cancel');
const stillOpenAfterCancel = dlg.open;

// Try duplicate submit -> prevented!
const dupEv = dispatchWin('submit', { target: slowForm, submitter: publishBtn });

// Non-persisted initial pageshow must NOT close an active loading modal; bfcache pageshow (persisted: true) MUST reset
dispatchWin('pageshow', { persisted: false });
const stillOpenAfterInitialPageshow = dlg.open;
dispatchWin('pageshow', { persisted: true });
const closedAfterPageshow = !dlg.open;
const submittingCleared = slowForm.getAttribute('data-feedback-submitting') === null;

// 2) Fast POST form waits 220ms before opening loading modal
const fastForm = mkEl('form');
fastForm.setAttribute('method', 'post');
allForms.push(fastForm);
const saveBtn = mkEl('button');
saveBtn.textContent = '保存修改';
saveBtn.form = fastForm;
dispatchWin('submit', { target: fastForm, submitter: saveBtn });
const openBeforeDelay = dlg.open;
const lastTimeout = timeouts[timeouts.length - 1];
lastTimeout.fn();
const openAfterDelay = dlg.open;
const fastTitle = head.children[1].children[0].textContent;
dispatchWin('pageshow', { persisted: true });

// 3) Theme switcher & defaultPrevented submit must NOT open modal
const themeForm = mkEl('form');
themeForm.className = 'theme-switcher';
themeForm.setAttribute('method', 'post');
dispatchWin('submit', { target: themeForm });
const openAfterTheme = dlg.open;

const preventedForm = mkEl('form');
preventedForm.setAttribute('method', 'post');
dispatchWin('submit', { target: preventedForm, defaultPrevented: true });
const openAfterPrevented = dlg.open;

// 4) Download form (history/backup) uses fetch, triggers blob download, and reflects X-Backup-Media-Truncated
const backupForm = mkEl('form');
backupForm.setAttribute('method', 'post');
backupForm.setAttribute('action', '/dashboard/admin/history/backup');
backupForm.setAttribute('data-download-submit', '1');
backupForm.setAttribute('data-pending-immediate', '1');
backupForm.setAttribute('data-pending-title', '正在打包历史数据备份');
allForms.push(backupForm);

function makeHeaders(map) {
  const lowered = {};
  Object.keys(map).forEach((k) => { lowered[k.toLowerCase()] = map[k]; });
  return { get: (k) => (Object.prototype.hasOwnProperty.call(lowered, String(k).toLowerCase()) ? lowered[String(k).toLowerCase()] : null) };
}

function flushDownload() {
  return Promise.resolve().then(() => new Promise((r) => origDateNow && setImmediate(r)));
}

(async () => {
  // 4a) X-Backup-Media-Truncated: 0 -> normal green success modal
  nextFetchResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({
      'Content-Disposition': 'attachment; filename="backup-2026.zip"',
      'X-Backup-Media-Truncated': '0',
    }),
    blob: () => Promise.resolve({ size: 128 }),
  };
  const dlEv = dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const afterDl = {
    prevented: dlEv.defaultPrevented,
    downloaded: downloaded.slice(),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    className: dlg.className,
    submittingCleared: backupForm.getAttribute('data-feedback-submitting') === null,
  };

  // 4b) X-Backup-Media-Truncated: 3 -> warn modal reporting omitted images before history clear
  nextFetchResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({
      'Content-Disposition': 'attachment; filename="backup-partial-2026.zip"',
      'X-Backup-Media-Truncated': '3',
    }),
    blob: () => Promise.resolve({ size: 256 }),
  };
  const dlTruncEv = dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const afterDlTruncated = {
    prevented: dlTruncEv.defaultPrevented,
    downloaded: downloaded.slice(-1),
    title: head.children[1].children[0].textContent,
    message: dBody.children[0].textContent,
    className: dlg.className,
    submittingCleared: backupForm.getAttribute('data-feedback-submitting') === null,
  };

  // 4c) Unknown counts still allow downloads, but must not imply all images were saved.
  const afterDlInvalidHdr = [];
  for (const value of [null, '-2', '3x', '9007199254740993']) {
    const fields = {'Content-Disposition': 'attachment; filename="backup-invalid-hdr.zip"'};
    if (value !== null) fields['X-Backup-Media-Truncated'] = value;
    nextFetchResponse = {
      ok: true, status: 200, headers: makeHeaders(fields),
      blob: () => Promise.resolve({ size: 64 }),
    };
    const before = downloaded.length;
    dispatchWin('submit', { target: backupForm });
    await flushDownload();
    afterDlInvalidHdr.push({
      value, downloaded: downloaded.slice(before),
      message: dBody.children[0].textContent,
      className: dlg.className,
    });
  }

  const conflict = '无法恢复「presets/1. ' + 'long-name-'.repeat(15) + 'guide.md」。请检查文件内容。';
  nextFetchResponse = {ok: false, status: 409, text: () => Promise.resolve(conflict)};
  const beforeConflict = downloaded.length;
  dispatchWin('submit', { target: backupForm });
  await flushDownload();
  const conflictResult = {
    message: dBody.children[0].textContent,
    role: dlg.getAttribute('role'),
    retry: backupForm.getAttribute('data-feedback-submitting') === null,
    downloaded: downloaded.slice(beforeConflict),
  };

  // 5) Public API: loading -> error transition
  window.__dashboardFeedback.showLoading('正在发送微信回复', '请稍候');
  const apiLoadingBusy = dlg.getAttribute('aria-busy') === 'true';
  window.__dashboardFeedback.showError('发送失败', '微信接口返回超时');
  const apiErrorRole = dlg.getAttribute('role');
  const apiErrorMsg = dBody.children[0].textContent;

  console.log(JSON.stringify({
    firstSubmitAllowed: !ev1.defaultPrevented,
    submitterRemainedEnabled: !publishBtn.disabled,
    loadingClass: 'feedback-dialog feedback-dialog--loading',
    elapsedText25,
    cancelBlocked: cancelEv.defaultPrevented && stillOpenAfterCancel,
    duplicateBlocked: dupEv.defaultPrevented,
    stillOpenAfterInitialPageshow,
    closedAfterPageshow,
    submittingCleared,
    openBeforeDelay,
    delayMs: lastTimeout.ms,
    openAfterDelay,
    fastTitle,
    openAfterTheme,
    openAfterPrevented,
    afterDl,
    afterDlTruncated,
    afterDlInvalidHdr,
    conflictResult,
    apiLoadingBusy,
    apiErrorRole,
    apiErrorMsg,
  }));
})();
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
        self.assertTrue(out["firstSubmitAllowed"])
        self.assertTrue(out["submitterRemainedEnabled"])
        self.assertEqual(out["elapsedText25"], "已等待 2.5 秒")
        self.assertTrue(out["cancelBlocked"])
        self.assertTrue(out["duplicateBlocked"])
        self.assertTrue(out["stillOpenAfterInitialPageshow"])
        self.assertTrue(out["closedAfterPageshow"])
        self.assertTrue(out["submittingCleared"])
        self.assertFalse(out["openBeforeDelay"])
        self.assertEqual(out["delayMs"], 220)
        self.assertTrue(out["openAfterDelay"])
        self.assertEqual(out["fastTitle"], "正在执行：保存修改")
        self.assertFalse(out["openAfterTheme"])
        self.assertFalse(out["openAfterPrevented"])
        self.assertTrue(out["afterDl"]["prevented"])
        self.assertEqual(out["afterDl"]["downloaded"], [{"href": "blob:mock-1", "download": "backup-2026.zip"}])
        self.assertEqual(out["afterDl"]["title"], "备份已打包并开始下载")
        self.assertIn("backup-2026.zip", out["afterDl"]["message"])
        self.assertEqual(out["afterDl"]["className"], "feedback-dialog feedback-dialog--success")
        self.assertTrue(out["afterDl"]["submittingCleared"])
        self.assertTrue(out["afterDlTruncated"]["prevented"])
        self.assertEqual(
            out["afterDlTruncated"]["downloaded"],
            [{"href": "blob:mock-1", "download": "backup-partial-2026.zip"}],
        )
        self.assertEqual(out["afterDlTruncated"]["title"], "备份已下载（部分图片已略过）")
        self.assertEqual(out["afterDlTruncated"]["className"], "feedback-dialog feedback-dialog--warn")
        self.assertIn("backup-partial-2026.zip", out["afterDlTruncated"]["message"])
        warning = out["afterDlTruncated"]["message"]
        self.assertIn("3 张图片未打包", warning)
        self.assertIn("64 MB", warning)
        self.assertIn("文件不可读", warning)
        self.assertIn("历史发生变更", warning)
        self.assertIn("清空历史前", warning)
        self.assertTrue(out["afterDlTruncated"]["submittingCleared"])
        self.assertEqual(len(out["afterDlInvalidHdr"]), 4)
        for result in out["afterDlInvalidHdr"]:
            with self.subTest(header=result["value"]):
                self.assertEqual([f["download"] for f in result["downloaded"]], ["backup-invalid-hdr.zip"])
                self.assertEqual(result["className"], "feedback-dialog feedback-dialog--warn")
                self.assertIn("无法确认", result["message"])
                self.assertIn("backup-manifest.json", result["message"])
                self.assertIn("清空历史前", result["message"])
        self.assertIn("presets/1. " + "long-name-" * 15 + "guide.md", out["conflictResult"]["message"])
        self.assertEqual(out["conflictResult"]["role"], "alertdialog")
        self.assertTrue(out["conflictResult"]["retry"])
        self.assertEqual(out["conflictResult"]["downloaded"], [])
        self.assertTrue(out["apiLoadingBusy"])
        self.assertEqual(out["apiErrorRole"], "alertdialog")
        self.assertEqual(out["apiErrorMsg"], "微信接口返回超时")

    def test_feedback_modal_server_markup_for_ai_review_learned_backup_and_probe(self):
        from support_backend.dashboard_models import _render_probe_result_card

        draft = self.store.create_preset_draft(
            mode="create",
            preset_id="preset_test_modal",
            title="测试模板",
            aliases=("测试提问",),
            applicability="通用咨询",
            body="测试回复内容",
            created_by="admin",
        )
        did = int(draft["draft_id"])
        self.store.set_preset_draft_review(
            did,
            ai_review_status="rejected",
            reasons=("内容疑似包含个案信息", "未说明适用范围"),
            suggestion="请改为通用规则并删除个案细节",
            reviewed_by="admin",
        )

        auth_hdr = {"authorization": _basic_auth("admin", "admin-test-password")}
        rejected_page = self.client.request(
            "GET",
            f"/dashboard/presets?tab=draft&result=ai-rejected&draft_id={did}",
            headers=auth_hdr,
        )
        self.assertEqual(rejected_page.status_code, 200)
        self.assertIn('data-feedback-title="AI 终审未通过"', rejected_page.text)
        self.assertIn("内容疑似包含个案信息", rejected_page.text)
        self.assertIn("修改建议：请改为通用规则并删除个案细节", rejected_page.text)
        self.assertIn('data-pending-immediate="1"', rejected_page.text)
        self.assertIn('data-pending-title="正在进行 AI 终审并发布"', rejected_page.text)

        published_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=published&result=published",
            headers=auth_hdr,
        )
        self.assertEqual(published_page.status_code, 200)
        self.assertIn('data-feedback-title="AI 终审通过并已发布"', published_page.text)

        learned_page = self.client.request(
            "GET",
            "/dashboard/presets?tab=learned&result=approved",
            headers=auth_hdr,
        )
        self.assertEqual(learned_page.status_code, 200)
        self.assertIn('<p class="form-notice" role="status">规则已批准并立即生效。</p>', learned_page.text)

        admin_page = self.client.request("GET", "/dashboard/admin", headers=auth_hdr)
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('data-download-submit="1"', admin_page.text)
        self.assertIn('data-pending-title="正在打包历史数据备份"', admin_page.text)

        probe_html = _render_probe_result_card(
            {
                "ok": False,
                "model_id": "deepseek-main",
                "model_name": "deepseek-chat",
                "protocol": "openai_chat",
                "duration_ms": 1240,
                "message": "连接超时",
            }
        )
        self.assertIn('data-feedback-modal="1"', probe_html)
        self.assertIn('data-feedback-keep="1"', probe_html)
        self.assertIn('data-feedback-kind="error"', probe_html)
        self.assertIn('data-feedback-title="模型连通测试失败"', probe_html)

if __name__ == "__main__":
    unittest.main()
