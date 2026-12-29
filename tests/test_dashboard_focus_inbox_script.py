from __future__ import annotations

import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

if __package__:
    from tests._dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsFocusInboxScript(_DashboardRouteTestsSupport):
    def test_pass2_focus_case_only_inbox_cookie_path_redirects_batch_cap_lazy_loads_and_js(self) -> None:
        import json as _json
        import re as _re
        import shutil
        import subprocess
        from unittest import mock

        from support_backend.dashboard import (
            _ADMIN_ALLOWLIST_SCRIPT,
            _EVAL_PROGRESS_SCRIPT,
            _LIBRARIAN_RESULT_NOTICES,
            _LIBRARIAN_TABS_SCRIPT,
            _THEME_SWITCH_SCRIPT,
        )
        from support_backend.notifications import NOTIFICATION_SCRIPT
        from support_backend.decision_client import DecisionAnswer
        from support_backend.eval_workspace import EvalWorkspace
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry

        admin_auth = self._request_headers("admin", "admin-test-password")
        lib_auth = self._request_headers("librarian", "librarian-test-password")
        base_post = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }

        # 1) Unused legacy notice keys removed
        for obsolete in ("replied-closed", "replied-draft", "replied-closed-draft"):
            self.assertNotIn(obsolete, _LIBRARIAN_RESULT_NOTICES)

        # 2) Seed 15 open todo cases -> ?focus_case= for case #12 jumps to page 2 (page_size=10)
        seeded_cases = []
        for idx in range(15):
            seeded_cases.append(
                self.store.create_staff_case(
                    account_id="library",
                    reader_id=f"o_focus_reader_{idx}",
                    summary=f"聚焦翻页工单 #{idx + 1:02d}",
                    latest_message=f"需要定位到第2页 #{idx + 1:02d}",
                    case_kind="staff_todo",
                )
            )
        target_case = seeded_cases[11]  # index 11 -> page 2 when page_size=10
        focus_resp = self.client.request(
            "GET",
            f"/dashboard/librarian?view=cases&page_size=10&focus_case={target_case.case_id}",
            headers=admin_auth,
        )
        self.assertEqual(focus_resp.status_code, 200)
        self.assertIn(f'id="case-{target_case.case_id}"', focus_resp.text)
        self.assertIn("第 2 / 2 页（共 15 条）", focus_resp.text)
        self.assertIn("Path=/dashboard/", focus_resp.headers.get("set-cookie", ""))

        # Explicit cases_page=1 overrides focus_case auto-paging
        explicit_p1 = self.client.request(
            "GET",
            f"/dashboard/librarian?view=cases&page_size=10&cases_page=1&focus_case={target_case.case_id}",
            headers=admin_auth,
        )
        self.assertEqual(explicit_p1.status_code, 200)
        self.assertIn("第 1 / 2 页（共 15 条）", explicit_p1.text)
        self.assertNotIn(f'id="case-{target_case.case_id}"', explicit_p1.text)

        # 3) only=inbox lists-fragment fast path skips queue analytics and sets Path=/dashboard/
        with mock.patch.object(
            self.store,
            "dashboard_librarian_analytics",
            side_effect=AssertionError("queue analytics should not be queried for only=inbox"),
        ):
            only_inbox = self.client.request(
                "GET",
                "/dashboard/librarian/lists-fragment?view=inbox&only=inbox&page_size=20",
                headers=admin_auth,
            )
        self.assertEqual(only_inbox.status_code, 200)
        self.assertIn("Path=/dashboard/", only_inbox.headers.get("set-cookie", ""))
        inbox_payload = _json.loads(only_inbox.text)
        self.assertEqual(inbox_payload["queue_html"], "")
        self.assertIn('data-inbox-count="20"', inbox_payload["inbox_html"])

        # 4) _librarian_dashboard and _admin_dashboard reuse analytics counts without calling get_open_case_counts()
        with mock.patch.object(
            self.store,
            "get_open_case_counts",
            side_effect=AssertionError("duplicate get_open_case_counts query should be avoided"),
        ):
            r_lib = self.client.request("GET", "/dashboard/librarian", headers=admin_auth)
            self.assertEqual(r_lib.status_code, 200)
            self.assertIn('data-initial-open="15"', r_lib.text)
            r_adm = self.client.request("GET", "/dashboard/admin", headers=admin_auth)
            self.assertEqual(r_adm.status_code, 200)
            self.assertIn('data-initial-open="15"', r_adm.text)

        # 5) Case reply & close redirects preserve inbox_filter, cases_page, closed_page, page_size
        close_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[0].case_id}/close",
            body=urlencode(
                {
                    "confirm": "yes",
                    "resolution_note": "已电话回复",
                    "view": "cases",
                    "show": "all",
                    "inbox_filter": "unreplied",
                    "page_size": "20",
                    "cases_page": "2",
                    "closed_page": "3",
                }
            ).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(close_res.status_code, 303)
        close_loc = close_res.headers["location"]
        self.assertIn("view=cases", close_loc)
        self.assertIn("show=all", close_loc)
        self.assertIn("inbox_filter=unreplied", close_loc)
        self.assertIn("page_size=20", close_loc)
        self.assertIn("cases_page=2", close_loc)
        self.assertIn("closed_page=3", close_loc)
        self.assertIn("result=closed", close_loc)

        # Also preserves query params on case reply redirect (quota-blocked path)
        reply_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[1].case_id}/reply?inbox_filter=unreplied&cases_page=2&closed_page=2",
            body=urlencode({"reply_text": "你好", "view": "all", "reader_event_snapshot": 0}).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(reply_res.status_code, 303)
        reply_loc = reply_res.headers["location"]
        self.assertIn("inbox_filter=unreplied", reply_loc)
        self.assertIn("cases_page=2", reply_loc)
        self.assertIn("closed_page=2", reply_loc)

        # POST redirect also preserves inbox_filter=hide_replied
        hide_replied_close_res = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{seeded_cases[2].case_id}/close",
            body=urlencode(
                {
                    "confirm": "yes",
                    "resolution_note": "已电话回复",
                    "view": "inbox",
                    "inbox_filter": "hide_replied",
                    "page_size": "20",
                }
            ).encode(),
            headers={**base_post, **lib_auth},
        )
        self.assertEqual(hide_replied_close_res.status_code, 303)
        self.assertIn("inbox_filter=hide_replied", hide_replied_close_res.headers["location"])

        # 6) Batch promote staged form accepts >32 KiB payload (up to 128 KiB cap)
        staged_dir = Path(self.tempdir.name) / "articles"
        staged_dir.mkdir(parents=True, exist_ok=True)
        (staged_dir / "valid_doc.md").write_text("---\ntitle: 测试文档\n---\n这里是有效的正文内容。\n", encoding="utf-8")
        self.app.state.article_store = SimpleNamespace(root_dir=staged_dir)
        big_pairs = [("target", "background"), ("tab", "staged")]
        for i in range(180):
            big_pairs.append(("filename", f"staged_doc_{i:03d}_{'中' * 25}.md"))
        big_body = urlencode(big_pairs).encode("utf-8")
        self.assertGreater(len(big_body), 32768)
        self.assertLess(len(big_body), 131072)
        batch_res = self.client.request(
            "POST",
            "/dashboard/admin/rag/staged/promote-batch",
            body=big_body,
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(batch_res.status_code, 303)

        # 7) POST HTML routes emit GET-able current_path in theme switcher hidden next input
        root_dir = Path(__file__).resolve().parents[1]
        ws = EvalWorkspace(
            static_cases_path=root_dir / "data" / "seed-assets" / "eval" / "cases.jsonl",
            runtime_dir=Path(self.tempdir.name) / "eval_rt",
            corpus_dir=root_dir / "rag-poc" / "corpus",
            index_dir=Path(self.tempdir.name) / "no_idx",
            db_path=self.store.db_path,
            env_map={},
        )
        self.app.state.eval_workspace = ws
        reg = ModelRegistry(Path(self.tempdir.name) / "models.json", env={})
        reg.upsert_provider(
            provider_id="p1",
            name="P1",
            protocol="openai_chat",
            base_url="https://api.example.com/v1",
            api_key="sk-test-1234",
            default_timeout_seconds=10.0,
            enabled=True,
        )
        reg.upsert_model(
            {
                "id": "m1",
                "name": "M1",
                "provider_id": "p1",
                "model_name": "gpt-test",
                "capabilities": ["chat"],
                "enabled": True,
            }
        )
        self.app.state.model_registry = reg
        self.app.state.model_router = UnifiedModelRouter(
            reg,
            chat_caller=lambda *a, **kw: "ok",
            systemone_caller=lambda *a, **kw: ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 10),
        )
        dyn_presets = Path(self.tempdir.name) / "presets"
        dyn_presets.mkdir(parents=True, exist_ok=True)
        static_corpus = Path(self.tempdir.name) / "corpus"
        static_corpus.mkdir(parents=True, exist_ok=True)
        (static_corpus / "1. 开放时间.md").write_text(
            '---\nid: "preset_hours"\ntitle: "开放时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间"\n---\n每日 8:00-22:00 开放。\n',
            encoding="utf-8",
        )
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=static_corpus,
            dynamic_corpus_dir=Path(self.tempdir.name) / "dyn_corpus",
            dynamic_presets_dir=dyn_presets,
            runtime_index_dir=Path(self.tempdir.name) / "rt_idx",
            knowledge_responder=None,
            preset_catalog=None,
        )

        def _extract_theme_next(html_text: str) -> str:
            m = _re.search(
                r'action="/dashboard/theme"[^>]*><input type="hidden" name="next" value="([^"]+)"',
                html_text,
            )
            self.assertIsNotNone(m, "theme switcher next input missing")
            assert m is not None
            return m.group(1).replace("&amp;", "&")

        sb_post = self.client.request(
            "POST",
            "/dashboard/eval/sandbox",
            body=urlencode({"question": "图书续借", "msg_type": "text", "fixture_kind": "none"}).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(sb_post.status_code, 200)
        sb_next = _extract_theme_next(sb_post.text)
        self.assertEqual(sb_next, "/dashboard/eval?tab=sandbox")
        self.assertEqual(self.client.request("GET", sb_next, headers=admin_auth).status_code, 200)

        probe_post = self.client.request(
            "POST",
            "/dashboard/admin/models/probe",
            body=urlencode({"model_id": "m1"}).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(probe_post.status_code, 200)
        probe_next = _extract_theme_next(probe_post.text)
        self.assertEqual(probe_next, "/dashboard/admin/models")
        self.assertEqual(self.client.request("GET", probe_next, headers=admin_auth).status_code, 200)

        staged_edit_post = self.client.request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=urlencode(
                {
                    "filename": "valid_doc.md",
                    "tab": "staged",
                    "action": "validate",
                    "markdown_content": "---\ntitle: 测试文档\n---\n这里是有效的正文内容。\n",
                }
            ).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(staged_edit_post.status_code, 200)
        staged_next = _extract_theme_next(staged_edit_post.text)
        self.assertIn("/dashboard/admin/rag/staged/edit?filename=valid_doc.md", staged_next)
        self.assertEqual(self.client.request("GET", staged_next, headers=admin_auth).status_code, 200)

        preset_edit_post = self.client.request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "preset_hours",
                    "tab": "presets",
                    "action": "validate",
                    "markdown_content": '---\nid: "preset_hours"\ntitle: "开放时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间"\n---\n每日 8:00-22:00 开放。\n',
                }
            ).encode(),
            headers={**base_post, **admin_auth},
        )
        self.assertEqual(preset_edit_post.status_code, 200)
        preset_next = _extract_theme_next(preset_edit_post.text)
        self.assertIn("/dashboard/admin/rag/presets/edit?preset_id=preset_hours", preset_next)
        self.assertEqual(self.client.request("GET", preset_next, headers=admin_auth).status_code, 200)

        # 8) eval_workbench_page lazy-loads active_report on runs only & candidates on candidates only
        ws.reports_dir.mkdir(parents=True, exist_ok=True)
        (ws.reports_dir / "20261201-100000-all-deterministic.json").write_text(
            _json.dumps({"layer": "deterministic", "split": "all", "passed": True, "summary": {}, "results": []}),
            encoding="utf-8",
        )
        ws.candidates_path.parent.mkdir(parents=True, exist_ok=True)
        ws.candidates_path.write_text(
            _json.dumps({"question": "候选测试1"}) + "\n" + _json.dumps({"question": "候选测试2"}) + "\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(ws, "load_report", side_effect=AssertionError("load_report must not run off runs tab")),
            mock.patch.object(
                ws,
                "load_cached_candidates",
                side_effect=AssertionError("load_cached_candidates must not run off candidates tab"),
            ),
        ):
            r_cases = self.client.request("GET", "/dashboard/eval?tab=cases", headers=admin_auth)
            self.assertEqual(r_cases.status_code, 200)
            self.assertIn('评测报告 <span class="view-tab-count">1</span>', r_cases.text)
            self.assertIn('异常样本 <span class="view-tab-count">2</span>', r_cases.text)
            r_sb = self.client.request("GET", "/dashboard/eval?tab=sandbox", headers=admin_auth)
            self.assertEqual(r_sb.status_code, 200)

        # 9) JS syntax check (node --check) + behavioral Node tests for updated scripts
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate inline dashboard JS")
        for label, src in (
            ("_ADMIN_ALLOWLIST_SCRIPT", _ADMIN_ALLOWLIST_SCRIPT),
            ("_LIBRARIAN_TABS_SCRIPT", _LIBRARIAN_TABS_SCRIPT),
            ("_EVAL_PROGRESS_SCRIPT", _EVAL_PROGRESS_SCRIPT),
            ("_THEME_SWITCH_SCRIPT", _THEME_SWITCH_SCRIPT),
            ("NOTIFICATION_SCRIPT", NOTIFICATION_SCRIPT),
        ):
            chk = subprocess.run([node_bin, "--check"], input=src, text=True, capture_output=True)
            self.assertEqual(chk.returncode, 0, msg=f"{label}: {chk.stderr}")

        # Behavioral test: _EVAL_PROGRESS_SCRIPT stops on 401/403/404 and aligns badge tones
        eval_js_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function runEval(statusCode, payload) {
  let scheduled = 0;
  const feedItems = [];
  function mkEl(tag, attrs) {
    return {
      tag: tag || 'div',
      attributes: Object.assign({}, attrs || {}),
      children: [],
      className: '',
      textContent: '',
      style: { setProperty() {} },
      get firstChild() { return this.children[0] || null; },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      appendChild(c) { this.children.push(c); return c; },
      removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); },
    };
  }
  const feed = mkEl('ul');
  const els = {
    'eval-live-progress': mkEl('div', { 'data-running': '1' }),
    'eval-prog-bar': mkEl('span'),
    'eval-prog-label': mkEl('strong'),
    'eval-prog-time': mkEl('span'),
    'eval-prog-pass': mkEl('span'),
    'eval-prog-fail': mkEl('span'),
    'eval-prog-infra': mkEl('span'),
    'eval-prog-last': mkEl('span'),
    'eval-prog-feed': feed,
  };
  global.document = {
    getElementById(id) { return els[id] || null; },
    createElement(tag) { return mkEl(tag); },
  };
  global.location = { href: '' };
  global.setTimeout = () => { scheduled += 1; return scheduled; };
  global.clearTimeout = () => {};
  global.fetch = () => Promise.resolve({
    ok: statusCode >= 200 && statusCode < 300,
    status: statusCode,
    json: () => Promise.resolve(payload),
  });
  eval(src);
  return (async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
    feed.children.forEach((li) => {
      const disclosure = li.firstChild;
      if (disclosure.tag !== 'details' || disclosure.open) throw Error('expected collapsed progress row');
      const badge = disclosure.firstChild.firstChild.firstChild;
      feedItems.push({ cls: badge.className, txt: badge.textContent });
    });
    return { scheduled, feedItems };
  })();
}
(async () => {
  const s401 = await runEval(401, null);
  const s403 = await runEval(403, null);
  const s404 = await runEval(404, null);
  const s200 = await runEval(200, {
    running: true,
    job: {
      completed: 3, total_cases: 10, pct: 30, passed: 1, failed: 1, infra_errors: 1,
      recent_events: [
        { status: 'pass', case_id: 'c1', question: 'q1' },
        { status: 'fail', case_id: 'c2', question: 'q2' },
        { status: 'infra_error', case_id: 'c3', question: 'q3' },
      ],
    },
  });
  console.log(JSON.stringify({ s401, s403, s404, s200 }));
})();
"""
        ev_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", eval_js_harness],
                input=_EVAL_PROGRESS_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(ev_out["s401"]["scheduled"], 0)
        self.assertEqual(ev_out["s403"]["scheduled"], 0)
        self.assertEqual(ev_out["s404"]["scheduled"], 0)
        self.assertEqual(ev_out["s200"]["scheduled"], 1)
        self.assertEqual(
            ev_out["s200"]["feedItems"],
            [
                {"cls": "badge good", "txt": "PASS"},
                {"cls": "badge urgent", "txt": "FAIL"},
                {"cls": "badge ochre", "txt": "INFRA"},
            ],
        )

        # Behavioral test: _THEME_SWITCH_SCRIPT updates theme-color starting from system
        theme_js_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function mkMeta(attrs) {
  return {
    attributes: Object.assign({}, attrs || {}),
    parentNode: null,
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
  };
}
const headChildren = [];
const head = {
  appendChild(c) { c.parentNode = head; headChildren.push(c); return c; },
  removeChild(c) { const i = headChildren.indexOf(c); if (i >= 0) headChildren.splice(i, 1); c.parentNode = null; },
};
const csMeta = mkMeta({ name: 'color-scheme', content: 'light dark' });
head.appendChild(csMeta);
head.appendChild(mkMeta({ name: 'theme-color', content: '#f1ede3', media: '(prefers-color-scheme: light)' }));
head.appendChild(mkMeta({ name: 'theme-color', content: '#1a1917', media: '(prefers-color-scheme: dark)' }));
const rootAttrs = { 'data-theme': 'system' };
const formListeners = {};
const btns = ['light', 'dark', 'system'].map((val) => ({
  value: val,
  attrs: { 'aria-pressed': val === 'system' ? 'true' : 'false' },
  addEventListener() {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
}));
const form = {
  action: '/dashboard/theme',
  querySelectorAll() { return btns; },
  querySelector() { return null; },
  addEventListener(ev, fn) { formListeners[ev] = fn; },
};
global.window = { matchMedia: () => ({ matches: false }), fetch: null };
global.document = {
  head,
  documentElement: {
    classList: { add() {}, remove() {} },
    getAttribute(k) { return rootAttrs[k] || null; },
    setAttribute(k, v) { rootAttrs[k] = String(v); },
  },
  querySelector(sel) {
    if (sel === '.theme-switcher') return form;
    if (sel === 'meta[name="color-scheme"]') return csMeta;
    return null;
  },
  querySelectorAll(sel) {
    if (sel === 'meta[name="theme-color"]') {
      return headChildren.filter((m) => m.getAttribute('name') === 'theme-color');
    }
    return [];
  },
  createElement() { return mkMeta(); },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
function snapshot() {
  return {
    theme: rootAttrs['data-theme'],
    colorScheme: csMeta.getAttribute('content'),
    themeColors: headChildren
      .filter((m) => m.getAttribute('name') === 'theme-color')
      .map((m) => ({ content: m.getAttribute('content'), media: m.getAttribute('media') })),
  };
}
formListeners.submit({ submitter: { value: 'dark' }, preventDefault() {} });
const afterDark = snapshot();
formListeners.submit({ submitter: { value: 'light' }, preventDefault() {} });
const afterLight = snapshot();
formListeners.submit({ submitter: { value: 'system' }, preventDefault() {} });
const afterSystem = snapshot();
console.log(JSON.stringify({ afterDark, afterLight, afterSystem }));
"""
        th_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", theme_js_harness],
                input=_THEME_SWITCH_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(th_out["afterDark"]["themeColors"], [{"content": "#1a1917", "media": None}])
        self.assertEqual(th_out["afterLight"]["themeColors"], [{"content": "#f1ede3", "media": None}])
        self.assertEqual(len(th_out["afterSystem"]["themeColors"]), 2)

        # Verify _LIBRARIAN_TABS_SCRIPT toggles .urgent-banner and passes only=inbox when view=inbox
        self.assertIn("document.querySelectorAll('.urgent-banner')", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("fp.set('only','inbox')", _LIBRARIAN_TABS_SCRIPT)

        # Behavioral test: changing page_size on view=inbox marks queueDirty and refreshes queue on tab switch
        queue_dirty_harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
const replacedUrls = [];
const assignedUrls = [];
const loc = {
  href: 'https://dashboard.example/dashboard/librarian?view=inbox',
  search: '?view=inbox',
  assign(url) { assignedUrls.push(url); },
};
global.location = loc;
global.history = {
  replaceState(_s, _t, url) {
    replacedUrls.push(url);
    const u = new URL(url, loc.href);
    loc.href = u.href;
    loc.search = u.search;
  },
};
function mkEl(attrs) {
  const listeners = {};
  const attrsMap = Object.assign({}, attrs || {});
  const el = {
    hidden: false,
    value: attrsMap.value || '',
    className: '',
    innerHTML: '',
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrsMap ? attrsMap[k] : null; },
    setAttribute(k, v) { attrsMap[k] = String(v); if (k === 'href') el.href = String(v); },
    removeAttribute(k) { delete attrsMap[k]; },
    hasAttribute(k) { return k in attrsMap; },
    addEventListener(ev, fn) { listeners[ev] = fn; },
    trigger(ev, e) { if (listeners[ev]) listeners[ev](e); },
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
    contains() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  if (attrsMap.href) el.href = attrsMap.href;
  return el;
}
const linkAll = mkEl({ href: '/dashboard/librarian' });
const linkCases = mkEl({ href: '/dashboard/librarian?view=cases' });
const linkInbox = mkEl({ href: '/dashboard/librarian?view=inbox' });
const ps20 = mkEl({ href: '/dashboard/librarian?view=inbox&page_size=20', 'data-page-size': '20' });
ps20.closest = (sel) => (sel === 'a[data-page-size]' ? ps20 : null);
const psInput = mkEl({ value: '50' });
const nav = mkEl();
nav.querySelectorAll = (sel) => (sel === 'a[href]' ? [linkAll, linkCases, linkInbox] : []);
const q = mkEl();
const cl = mkEl();
const fb = mkEl();
const ib = mkEl();
const grid = mkEl();
grid.querySelector = (sel) => {
  if (sel === '.panel--queue-main') return q;
  if (sel === '.panel--recent-closed') return cl;
  return null;
};
const psCtrl = mkEl();
psCtrl.querySelector = () => null;
global.window = {
  fetch(url) {
    fetched.push(url);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        page_size: 20,
        queue_html: '<section class="panel--queue-main"><div>updated-queue-20</div></section>',
        inbox_html: '<section data-inbox-count="20" data-inbox-total="51"><div>updated-inbox-20</div></section>',
      }),
    });
  },
  DOMParser: function() {
    this.parseFromString = (html) => {
      const child = mkEl();
      child.className = 'panel--queue-main';
      child.innerHTML = html;
      child.appendChild(mkEl());
      return { body: { firstElementChild: child } };
    };
  },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'feedback') return fb;
    return null;
  },
  querySelector(sel) {
    if (sel === '.view-tabs') return nav;
    if (sel === '.dashboard-grid') return grid;
    if (sel === '.page-size-control') return psCtrl;
    if (sel === '.page-size-input') return psInput;
    return null;
  },
  querySelectorAll(sel) {
    if (sel.indexOf('.view-tabs a[href]') >= 0) return [linkAll, linkCases, linkInbox];
    if (sel.indexOf('.page-size-presets') >= 0) return [ps20];
    return [];
  },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
(async () => {
  // 1) Change page_size to 20 while on view=inbox -> fetches only=inbox and marks queueDirty=true
  psCtrl.trigger('click', { target: ps20, button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  // 2) Switch to view=cases -> clears queueDirty and fetches only=queue with page_size=20
  linkCases.trigger('click', { button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  // 3) Switch to view=all -> queueDirty is now false, so NO third fetch is issued
  linkAll.trigger('click', { button: 0, preventDefault() {} });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  console.log(JSON.stringify({ fetched, replacedUrls, assignedUrls, qHidden: q.hidden }));
})();
"""
        qd_out = _json.loads(
            subprocess.run(
                [node_bin, "-e", queue_dirty_harness],
                input=_LIBRARIAN_TABS_SCRIPT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        self.assertEqual(qd_out["assignedUrls"], [])
        self.assertEqual(len(qd_out["fetched"]), 2)
        self.assertIn("only=inbox", qd_out["fetched"][0])
        self.assertIn("page_size=20", qd_out["fetched"][0])
        self.assertIn("only=queue", qd_out["fetched"][1])
        self.assertIn("page_size=20", qd_out["fetched"][1])
        self.assertIn("view=cases", qd_out["fetched"][1])

if __name__ == "__main__":
    unittest.main()
