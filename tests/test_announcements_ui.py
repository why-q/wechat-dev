from __future__ import annotations

import base64
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    ANNOUNCEMENT_RESULT_NOTICES,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    render_announcements_page,
    render_librarian_announcement_trigger,
)
from support_backend.dashboard_librarian import render_librarian_workbench
from support_backend.notifications import NOTIFICATION_SCRIPT


class _VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth == 0:
            for key, val in attrs:
                if key.lower() in ("title", "placeholder", "aria-label", "label") and val:
                    self.parts.append(val)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.parts.append(data)


_FORBIDDEN_JARGON = (
    "字节",
    "UTF-8",
    "OpenID",
    "Markdown",
    "CSV",
    "SQLite",
    "API",
    "JSON",
    "HTML",
    "影子",
    "灰度",
    "热重载",
    "热卸载",
    "环境变量",
    "preset_id",
    "登录会话",
)


def _visible_text(html_out: str) -> str:
    parser = _VisibleTextExtractor()
    parser.feed(html_out)
    return "\n".join(parser.parts)


class _EventAttrCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.event_attrs: list[tuple[str, str]] = []
        self.script_tags: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.script_tags += 1
        for key, _ in attrs:
            if key.lower().startswith("on"):
                self.event_attrs.append((tag, key))


def _assert_csp_safe(tc: unittest.TestCase, html_out: str) -> None:
    collector = _EventAttrCollector()
    collector.feed(html_out)
    tc.assertEqual(collector.script_tags, 0)
    tc.assertEqual(collector.event_attrs, [])


def _sample_announcements() -> list[dict]:
    return [
        {
            "announcement_id": 10,
            "title": "本周五 14:00 借阅系统例行维护",
            "content": "维护期间自助借还机暂停约 30 分钟，请值班馆员提前引导读者至总服务台办理。",
            "is_pinned": True,
            "author_username": "admin_li",
            "author_display_name": "李馆长",
            "created_at_utc8": "2026-12-01 09:00",
            "updated_by": "admin_li",
            "updated_by_display_name": "李馆长",
            "updated_at_utc8": "2026-12-01 10:15",
            "last_sent_by": "admin_wang",
            "last_sent_by_display_name": "王主任",
            "published_at_utc8": "2026-12-01 10:00",
            "published_hm": "10:00",
            "publish_seq": 2,
            "send_count": 3,
            "is_resent": True,
            "edited_after_send": True,
            "is_edited": True,
        },
        {
            "announcement_id": 11,
            "title": "寒假开馆时间安排",
            "content": "寒假期间主馆开放时间为每日 08:30–17:30。\n二楼自习区照常开放。",
            "is_pinned": False,
            "author_username": "admin_zhao",
            "author_display_name": "赵老师",
            "created_at_utc8": "2026-12-02 08:30",
            "updated_by": "",
            "updated_by_display_name": "",
            "updated_at_utc8": "",
            "last_sent_by": "",
            "last_sent_by_display_name": "",
            "published_at_utc8": "2026-12-02 08:30",
            "published_hm": "08:30",
            "publish_seq": 3,
            "send_count": 1,
            "is_resent": False,
            "edited_after_send": False,
            "is_edited": False,
        },
    ]


class AnnouncementsPageTests(unittest.TestCase):
    def test_constants_and_result_notices_have_no_jargon(self) -> None:
        self.assertEqual(ANNOUNCEMENT_TITLE_MAX_LEN, 120)
        self.assertEqual(ANNOUNCEMENT_CONTENT_MAX_LEN, 4000)
        self.assertEqual(VALID_ANNOUNCEMENT_FILTERS, frozenset({"all", "pinned"}))
        expected_keys = {"created", "resent", "saved", "pinned", "unpinned", "deleted", "invalid", "not-found"}
        self.assertEqual(set(ANNOUNCEMENT_RESULT_NOTICES.keys()), expected_keys)
        for key, (msg, kind) in ANNOUNCEMENT_RESULT_NOTICES.items():
            self.assertIn(kind, ("info", "error"), f"Unexpected notice kind for {key}")
            for token in _FORBIDDEN_JARGON:
                self.assertNotIn(token, msg)
            self.assertNotIn("ID", msg)

    def test_admin_view_renders_composer_controls_badges_and_csp_safe_markup(self) -> None:
        items = _sample_announcements()
        notice_text, notice_kind = ANNOUNCEMENT_RESULT_NOTICES["resent"]
        html_out = render_announcements_page(
            items,
            counts={"total": 5, "pinned": 2},
            is_admin=True,
            active_filter="all",
            notice=notice_text,
            notice_kind=notice_kind,
        )

        # Notice & filter tabs
        self.assertIn(f'<p class="form-notice" role="status">{notice_text}</p>', html_out)
        self.assertIn('class="view-tabs"', html_out)
        self.assertIn('href="/dashboard/announcements" aria-current="page">全部公告 <span class="view-tab-count">5</span></a>', html_out)
        self.assertIn('href="/dashboard/announcements?filter=pinned">置顶公告 <span class="view-tab-count">2</span></a>', html_out)

        self.assertIn('aria-label="发布新公告"', html_out)
        self.assertIn('aria-controls="announcement-create"><svg', html_out)
        self.assertRegex(html_out, r'<dialog [^>]*id="announcement-create"[^>]*>.*?action="/dashboard/admin/announcements/create"')
        self.assertNotIn('data-auto-open', html_out)
        self.assertIn('action="/dashboard/admin/announcements/create"', html_out)
        self.assertIn('name="title" maxlength="120"', html_out)
        self.assertIn('name="content" rows="4" maxlength="4000"', html_out)
        self.assertIn('name="is_pinned" value="1"', html_out)
        self.assertIn(">发布公告</button>", html_out)

        # Board panel & item states
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', html_out)
        self.assertIn("共 2 条", html_out)
        for aid in (10, 11):
            self.assertIn(f'id="announcement-{aid}"><summary>', html_out)
        self.assertIn('class="badge ochre ann-pin-badge"', html_out)
        self.assertIn('class="ann-pin-icon"', html_out)
        self.assertIn('<span class="badge teal">已修订重发 · 第 3 次发送</span>', html_out)
        self.assertIn('<span class="badge muted">已编辑</span>', html_out)
        self.assertIn("王主任 · 重发于 2026-12-01 10:00 · 编辑于 2026-12-01 10:15", html_out)
        self.assertIn("赵老师 · 发布于 2026-12-02 08:30", html_out)

        # Admin pin/unpin controls
        self.assertIn('action="/dashboard/admin/announcements/10/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="0">', html_out)
        self.assertIn('aria-label="取消置顶"', html_out)
        self.assertIn('action="/dashboard/admin/announcements/11/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="1">', html_out)
        self.assertIn('aria-label="置顶公告"', html_out)

        self.assertIn('aria-label="编辑并重发"', html_out)
        self.assertIn('aria-controls="announcement-edit-10"><svg', html_out)
        self.assertEqual(html_out.count('class="badge ochre ann-pin-badge"'), sum(bool(item.get("is_pinned")) for item in items))
        self.assertIn('action="/dashboard/admin/announcements/10/edit"', html_out)
        self.assertIn('name="submit_action" value="resend">保存并重新发送</button>', html_out)
        self.assertIn('name="submit_action" value="save">仅保存修改</button>', html_out)
        self.assertIn('name="is_pinned" value="1" checked', html_out)

        # Two-step delete confirmation
        self.assertIn('aria-controls="announcement-delete-10"', html_out)
        self.assertIn('action="/dashboard/admin/announcements/10/delete"', html_out)
        self.assertIn('<input type="hidden" name="confirm" value="yes">', html_out)
        self.assertIn("确认删除此公告？", html_out)
        self.assertIn(">确认删除</button>", html_out)

        # Strict CSP: zero inline scripts or event handlers
        _assert_csp_safe(self, html_out)

        # Zero developer jargon in visible text
        visible = _visible_text(html_out)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_librarian_view_hides_admin_forms_and_contains_zero_jargon(self) -> None:
        html_out = render_announcements_page(
            _sample_announcements(),
            counts={"total": 2, "pinned": 1},
            is_admin=False,
            active_filter="all",
        )

        self.assertNotIn("ann-composer-panel", html_out)
        self.assertNotIn("/dashboard/admin/announcements/", html_out)
        self.assertNotIn("编辑并重发", html_out)
        self.assertNotIn("确认删除此公告", html_out)
        self.assertNotIn("取消置顶", html_out)
        self.assertIn("本周五 14:00 借阅系统例行维护", html_out)
        self.assertIn("寒假开馆时间安排", html_out)
        self.assertIn("已修订重发 · 第 3 次发送", html_out)
        self.assertIn("已编辑", html_out)
        self.assertNotIn("<script", html_out.lower())

        visible = _visible_text(html_out)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_empty_states_and_filter_tabs(self) -> None:
        admin_all = render_announcements_page([], is_admin=True, active_filter="all")
        self.assertIn("暂未发布公告，可在上方发布首条通知。", admin_all)
        self.assertIn('href="/dashboard/announcements" aria-current="page"', admin_all)
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', admin_all)

        lib_all = render_announcements_page([], is_admin=False, active_filter="all")
        self.assertIn("管理员暂未发布公告。", lib_all)
        self.assertNotIn("ann-composer-panel", lib_all)

        pinned_empty = render_announcements_page(
            [],
            counts={"total": 3, "pinned": 0},
            is_admin=True,
            active_filter="pinned",
        )
        self.assertIn("当前暂无置顶公告。", pinned_empty)
        self.assertIn('href="/dashboard/announcements?filter=pinned" aria-current="page"', pinned_empty)
        self.assertIn('<h2 id="ann-board-title">置顶公告</h2>', pinned_empty)
        self.assertIn('全部公告 <span class="view-tab-count">3</span>', pinned_empty)
        self.assertIn('置顶公告 <span class="view-tab-count">0</span>', pinned_empty)

        # Invalid filter falls back cleanly to "all"
        fallback_html = render_announcements_page([], is_admin=False, active_filter="unknown")
        self.assertIn('href="/dashboard/announcements" aria-current="page"', fallback_html)
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', fallback_html)

    def test_xss_escaping_in_announcements_page(self) -> None:
        xss = '</textarea><script>alert("xss")</script><img src=x onerror=alert(1)>'
        items = [
            {
                "announcement_id": 99,
                "title": xss,
                "content": xss,
                "is_pinned": True,
                "author_username": xss,
                "author_display_name": xss,
                "last_sent_by_display_name": xss,
                "published_at_utc8": xss,
                "updated_at_utc8": xss,
                "send_count": 2,
                "edited_after_send": True,
            }
        ]
        html_out = render_announcements_page(
            items,
            is_admin=True,
            active_filter="all",
            notice=xss,
            notice_kind="error",
        )
        self.assertIn('class="form-notice form-notice--error"', html_out)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img ", html_out)
        self.assertIn("&lt;/textarea&gt;&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        _assert_csp_safe(self, html_out)


class LibrarianAnnouncementTriggerTests(unittest.TestCase):
    def test_trigger_hides_dot_when_read_and_shows_when_unread(self) -> None:
        read_html = render_librarian_announcement_trigger(username="lib_zhang")
        self.assertIn('id="dashboard-ann-wrap"', read_html)
        self.assertIn('id="dashboard-ann-btn"', read_html)
        self.assertIn('data-user="lib_zhang"', read_html)
        self.assertIn('id="dashboard-ann-popover"', read_html)
        self.assertIn('id="dashboard-ann-popover-open"', read_html)
        self.assertIn('id="dashboard-ann-popover-close"', read_html)
        self.assertIn("有新的公告", read_html)
        self.assertIn('class="ann-bell-btn"', read_html)
        self.assertNotIn("is-unread", read_html)
        self.assertIn('data-feed-url="/dashboard/announcements/feed"', read_html)
        self.assertIn('data-read-url="/dashboard/announcements/read"', read_html)
        self.assertIn('data-unread="0"', read_html)
        self.assertIn('data-total="0"', read_html)
        self.assertIn('data-latest-seq="0"', read_html)
        self.assertIn('data-auto-open="0"', read_html)
        self.assertIn('aria-haspopup="dialog"', read_html)
        self.assertIn('aria-controls="dashboard-ann-dialog"', read_html)
        self.assertIn('aria-label="查看公告"', read_html)
        self.assertIn('title="查看公告"', read_html)
        self.assertIn('width="18" height="18"', read_html)
        self.assertIn('stroke-width="1.6"', read_html)
        self.assertIn('<span class="ann-bell-dot" id="dashboard-ann-dot" hidden aria-hidden="true"></span>', read_html)
        _assert_csp_safe(self, read_html)

        unread_html = render_librarian_announcement_trigger(
            unread_count=3,
            total_count=8,
            latest_seq=14,
            auto_open=True,
        )
        self.assertIn('class="ann-bell-btn is-unread"', unread_html)
        self.assertIn('data-unread="3"', unread_html)
        self.assertIn('data-total="8"', unread_html)
        self.assertIn('data-latest-seq="14"', unread_html)
        self.assertIn('data-auto-open="1"', unread_html)
        self.assertIn('aria-label="查看公告（3 条未读）"', unread_html)
        self.assertIn('title="查看公告（3 条未读）"', unread_html)
        self.assertIn('<span class="ann-bell-dot" id="dashboard-ann-dot" aria-hidden="true"></span>', unread_html)
        _assert_csp_safe(self, unread_html)

        # Negative values clamp cleanly to 0
        clamped_html = render_librarian_announcement_trigger(unread_count=-5, total_count=-1, latest_seq=-2)
        self.assertIn('data-unread="0"', clamped_html)
        self.assertIn('data-total="0"', clamped_html)
        self.assertIn('data-latest-seq="0"', clamped_html)
        self.assertIn('id="dashboard-ann-dot" hidden', clamped_html)

        visible = _visible_text(read_html + unread_html)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_modal_script_sha256_and_zero_innerhtml(self) -> None:
        expected_sha = base64.b64encode(
            hashlib.sha256(ANNOUNCEMENT_MODAL_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        self.assertEqual(ANNOUNCEMENT_MODAL_SCRIPT_SHA256, expected_sha)
        self.assertNotIn("innerHTML", ANNOUNCEMENT_MODAL_SCRIPT)
        self.assertNotIn("outerHTML", ANNOUNCEMENT_MODAL_SCRIPT)
        self.assertNotIn("insertAdjacentHTML", ANNOUNCEMENT_MODAL_SCRIPT)

    def test_librarian_workbench_no_longer_renders_inline_pinned_strip(self) -> None:
        html_out = render_librarian_workbench({}, inbox_html="", notice="工单已更新。")
        self.assertNotIn("pinned-announcements", html_out)
        self.assertNotIn("pinned-board-strip", html_out)
        self.assertIn('class="form-notice"', html_out)
        self.assertIn('class="metric-strip"', html_out)
        _assert_csp_safe(self, html_out)


class AnnouncementModalScriptRuntimeTests(unittest.TestCase):
    def test_modal_script_lifecycle_xss_auto_open_events_sync_and_retry(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute ANNOUNCEMENT_MODAL_SCRIPT runtime tests")

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(cfg) {
  const storage = Object.assign({}, cfg.storage || {});
  const fetchCalls = [];
  const replaceCalls = [];
  const winListeners = {};
  let innerHtmlAssignments = 0;
  let btnFocused = 0;

  function makeClassList(el) {
    return {
      add(...names) {
        const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
        names.forEach((n) => cur.add(n));
        el.className = Array.from(cur).join(' ');
      },
      remove(...names) {
        const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
        names.forEach((n) => cur.delete(n));
        el.className = Array.from(cur).join(' ');
      },
      contains(n) {
        return String(el.className || '').split(/\s+/).includes(n);
      },
      toggle(n, force) {
        const has = this.contains(n);
        const on = force === undefined ? !has : Boolean(force);
        if (on) this.add(n);
        else this.remove(n);
        return on;
      },
    };
  }

  function mkNode(tag, attrs) {
    const listeners = {};
    const node = {
      tagName: String(tag || 'div').toUpperCase(),
      attributes: Object.assign({}, attrs || {}),
      dataset: {},
      children: [],
      parentNode: null,
      id: (attrs && attrs.id) || '',
      className: (attrs && attrs.class) || '',
      textContent: '',
      title: (attrs && attrs.title) || '',
      hidden: Boolean(attrs && 'hidden' in attrs),
      open: false,
      scrolledIntoView: null,
      get firstChild() { return this.children[0] || null; },
      get innerHTML() { return ''; },
      set innerHTML(_v) { innerHtmlAssignments += 1; },
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
      setAttribute(k, v) {
        const sv = String(v);
        this.attributes[k] = sv;
        if (k === 'id') this.id = sv;
        if (k === 'class') this.className = sv;
        if (k === 'open') this.open = true;
      },
      removeAttribute(k) {
        delete this.attributes[k];
        if (k === 'open') this.open = false;
      },
      addEventListener(ev, fn) {
        if (!listeners[ev]) listeners[ev] = [];
        listeners[ev].push(fn);
      },
      dispatch(ev, payload) {
        (listeners[ev] || []).forEach((fn) => fn(payload || { target: this, preventDefault() {} }));
      },
      click() { this.dispatch('click', { target: this, preventDefault() {} }); },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const i = this.children.indexOf(child);
        if (i >= 0) {
          this.children.splice(i, 1);
          child.parentNode = null;
        }
        return child;
      },
      showModal() { this.open = true; this.attributes.open = ''; },
      close() {
        this.open = false;
        delete this.attributes.open;
        this.dispatch('close', { target: this });
      },
      scrollIntoView(arg) { this.scrolledIntoView = arg || true; },
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const out = [];
        const walk = (n) => {
          for (const ch of n.children) {
            let match = false;
            if (sel.startsWith('.')) {
              match = ch.classList.contains(sel.slice(1));
            } else if (sel.startsWith('#')) {
              match = ch.id === sel.slice(1);
            } else {
              match = ch.tagName.toLowerCase() === sel.toLowerCase();
            }
            if (match) out.push(ch);
            walk(ch);
          }
        };
        walk(this);
        return out;
      },
    };
    node.classList = makeClassList(node);
    return node;
  }

  const body = mkNode('body');
  const elems = {};
  let btn = null;
  let dot = null;
  let pop = null;
  let popOpen = null;
  let popClose = null;
  let popTitle = null;
  let popSub = null;
  if (!cfg.noButton) {
    const unread = cfg.unread !== undefined ? cfg.unread : 0;
    const total = cfg.total !== undefined ? cfg.total : 0;
    const seq = cfg.latestSeq !== undefined ? cfg.latestSeq : 0;
    const autoOpen = cfg.autoOpen ? '1' : '0';
    const user = cfg.user !== undefined ? cfg.user : 'lib_zhang';
    btn = mkNode('button', {
      id: 'dashboard-ann-btn',
      class: unread > 0 ? 'ann-bell-btn is-unread' : 'ann-bell-btn',
      'data-feed-url': '/dashboard/announcements/feed',
      'data-read-url': '/dashboard/announcements/read',
      'data-unread': String(unread),
      'data-total': String(total),
      'data-latest-seq': String(seq),
      'data-auto-open': autoOpen,
      'data-user': user,
      'aria-label': unread > 0 ? ('查看公告（' + unread + ' 条未读）') : '查看公告',
    });
    btn.focus = () => { btnFocused += 1; };
    dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot' });
    dot.hidden = unread <= 0;
    btn.appendChild(dot);
    pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover' });
    pop.hidden = true;
    popOpen = mkNode('button', { id: 'dashboard-ann-popover-open', class: 'ann-bell-popover-main' });
    popTitle = mkNode('span', { id: 'dashboard-ann-popover-title', class: 'ann-bell-popover-title' });
    popTitle.textContent = '有新的公告';
    popSub = mkNode('span', { id: 'dashboard-ann-popover-sub', class: 'ann-bell-popover-sub' });
    popSub.textContent = '点击查看最新公告';
    popOpen.appendChild(popTitle);
    popOpen.appendChild(popSub);
    popClose = mkNode('button', { id: 'dashboard-ann-popover-close', class: 'ann-bell-popover-close' });
    pop.appendChild(popOpen);
    pop.appendChild(popClose);
    body.appendChild(btn);
    body.appendChild(pop);
    elems['dashboard-ann-btn'] = btn;
    elems['dashboard-ann-dot'] = dot;
    elems['dashboard-ann-popover'] = pop;
    elems['dashboard-ann-popover-open'] = popOpen;
    elems['dashboard-ann-popover-close'] = popClose;
    elems['dashboard-ann-popover-title'] = popTitle;
    elems['dashboard-ann-popover-sub'] = popSub;
  }

  const locUrl = new URL(cfg.url || 'https://dashboard.example/dashboard/librarian');
  global.AbortController = function() {
    this.signal = { aborted: false };
    this.abort = () => { this.signal.aborted = true; };
  };
  global.window = {
    AbortController: global.AbortController,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: {
      href: locUrl.toString(),
      pathname: locUrl.pathname,
      search: locUrl.search,
      hash: locUrl.hash,
    },
    history: {
      replaceState(_st, _t, nextUrl) { replaceCalls.push(nextUrl); },
    },
    addEventListener(ev, fn) {
      if (!winListeners[ev]) winListeners[ev] = [];
      winListeners[ev].push(fn);
    },
    dispatchEvent(ev) {
      (winListeners[ev.type] || []).forEach((fn) => fn(ev));
    },
  };
  global.document = {
    body,
    contains(el) {
      let p = el;
      while (p) { if (p === body) return true; p = p.parentNode; }
      return false;
    },
    getElementById(id) {
      if (elems[id]) return elems[id];
      return body.querySelector('#' + id);
    },
    createElement(tag) { return mkNode(tag); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};
  let fetchIdx = 0;
  const fetchHandlers = cfg.fetchHandlers || [];
  global.fetch = (url, opts) => {
    fetchCalls.push({ url, method: (opts && opts.method) || 'GET', opts: opts || {} });
    const handler = fetchHandlers[fetchIdx++];
    if (!handler) return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ items: [], total: 0, unread_count: 0, latest_seq: 0 }) });
    if (handler.reject) return Promise.reject(new Error(handler.reject));
    return Promise.resolve({
      ok: handler.ok !== undefined ? handler.ok : true,
      status: handler.status || 200,
      json: () => Promise.resolve(handler.json || {}),
    });
  };

  eval(scriptSrc);

  async function flush() {
    for (let i = 0; i < 16; i++) await Promise.resolve();
  }

  return (async () => {
    await flush();
    if (cfg.run) {
      await cfg.run({ btn, dot, pop, popOpen, popClose, popTitle, popSub, body, storage, winListeners, fetchCalls, flush });
      await flush();
    }
    const dlg = body.querySelector('#dashboard-ann-dialog');
    const items = dlg ? dlg.querySelectorAll('.ann-modal-item').map((li) => ({
      id: li.getAttribute('data-ann-id'),
      open: li.open,
      cls: li.className,
      focused: li.classList.contains('is-focused'),
      scrolled: li.scrolledIntoView,
      title: (li.querySelector('.ann-modal-item-title') || {}).textContent || '',
      meta: (li.querySelector('.ann-modal-item-meta') || {}).textContent || '',
      body: (li.querySelector('.ann-modal-item-body') || {}).textContent || '',
      badges: li.querySelectorAll('.badge').map((b) => b.textContent),
    })) : [];
    const states = dlg ? dlg.querySelectorAll('.ann-modal-state').map((p) => p.textContent) : [];
    const metaEl = dlg ? dlg.querySelector('.ann-modal-meta') : null;
    const titleEl = dlg ? dlg.querySelector('#dashboard-ann-title') : null;
    return {
      hasDialog: Boolean(dlg),
      dialogOpen: Boolean(dlg && dlg.open),
      dialogTitle: titleEl ? titleEl.textContent : '',
      dialogMeta: metaEl ? metaEl.textContent : '',
      items,
      states,
      fetchCalls,
      replaceCalls,
      storage: Object.assign({}, storage),
      dotHidden: dot ? dot.hidden : null,
      popHidden: pop ? pop.hidden : null,
      popTitle: popTitle ? popTitle.textContent : '',
      popSub: popSub ? popSub.textContent : '',
      btnUnread: btn ? btn.getAttribute('data-unread') : null,
      btnTotal: btn ? btn.getAttribute('data-total') : null,
      btnSeq: btn ? btn.getAttribute('data-latest-seq') : null,
      btnAria: btn ? btn.getAttribute('aria-label') : null,
      btnIsUnread: btn ? btn.classList.contains('is-unread') : null,
      btnFocused,
      winListenerKeys: Object.keys(winListeners),
      innerHtmlAssignments,
    };
  })();
}

(async () => {
  const xss = '<script>alert("xss")<\/script><img src=x onerror=alert(1)>';
  const sampleFeed = {
    total: 2,
    unread_count: 1,
    latest_seq: 9,
    items: [
      {
        announcement_id: 10,
        publish_seq: 8,
        title: xss,
        content: '正文含 XSS：' + xss,
        is_pinned: true,
        is_unread: true,
        send_count: 3,
        is_resent: true,
        edited_after_send: true,
        sender_name: '王主任',
        published_at_utc8: '2026-12-01 10:00',
        updated_at_utc8: '2026-12-01 10:15',
      },
      {
        announcement_id: 11,
        publish_seq: 7,
        title: '寒假开馆时间安排',
        content: '每日 08:30–17:30 开放。',
        is_pinned: false,
        is_unread: false,
        send_count: 1,
        is_resent: false,
        edited_after_send: false,
        author_display_name: '赵老师',
        published_at_utc8: '2026-12-02 08:30',
      },
    ],
  };

  const _now = new Date();
  const todayStr = String(_now.getFullYear()) + '-' + (_now.getMonth() + 1 < 10 ? '0' : '') + String(_now.getMonth() + 1) + '-' + (_now.getDate() < 10 ? '0' : '') + String(_now.getDate());
  const seenTodayStorage = () => ({ 'library_dashboard_ann_daily_shown_v1:lib_zhang': todayStr });

  // 1) Absent button: complete no-op
  const absent = await runScenario({ noButton: true });

  // 2) Click open (already seen today, has 1 unread -> popover visible initially, click hides popover & marks read)
  let openState = null;
  let initialPopState = null;
  const clickFlow = await runScenario({
    unread: 1,
    total: 2,
    latestSeq: 9,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: sampleFeed },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 9, unread_count: 0, latest_seq: 9, total: 2 } },
    ],
    run: async ({ btn, pop, popTitle, popSub, body, flush }) => {
      initialPopState = { hidden: pop.hidden, title: popTitle.textContent, sub: popSub.textContent };
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      openState = { open: dlg.open, popHidden: pop.hidden };
      // Backdrop click closes dialog and restores focus to trigger button
      dlg.dispatch('click', { target: dlg });
    },
  });

  // 2b) Daily first visit auto-opens once per day (when total > 0) even without login cookie
  const dailyFirstVisit = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: { 'library_dashboard_ann_daily_shown_v1:lib_zhang': '2026-01-01' },
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0 }) },
    ],
  });
  const dailySecondVisit = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: seenTodayStorage(),
  });
  const dailyZeroAnnouncements = await runScenario({
    unread: 0,
    total: 0,
    latestSeq: 0,
    autoOpen: false,
    storage: {},
  });

  // 3) Auto-open on login (data-auto-open="1") + URL cleanup + hash focus
  const loginAuto = await runScenario({
    unread: 1,
    total: 2,
    latestSeq: 9,
    autoOpen: true,
    storage: seenTodayStorage(),
    url: 'https://dashboard.example/dashboard/librarian?view=cases&announcements=open#announcement-11',
    fetchHandlers: [
      { ok: true, status: 200, json: sampleFeed },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 9, unread_count: 0, latest_seq: 9, total: 2 } },
    ],
  });

  // 4) Query param ?announcements=open triggers open even when data-auto-open="0"
  const queryAuto = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    autoOpen: false,
    storage: seenTodayStorage(),
    url: 'https://dashboard.example/dashboard/librarian?announcements=open',
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0 }) },
    ],
  });

  // 5) Custom events: dashboard:announcement-state shows popover with title, close dismisses popover keeping dot, popover click opens modal focused on latestId
  let afterStateEvt = null;
  let afterPopClose = null;
  const customEvents = await runScenario({
    unread: 0,
    total: 2,
    latestSeq: 9,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: Object.assign({}, sampleFeed, { unread_count: 0, latest_seq: 16, total: 10 }) },
    ],
    run: async ({ dot, btn, pop, popOpen, popClose, popTitle, popSub, flush }) => {
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 4, totalCount: 10, latestSeq: 15, hasNew: true, latestTitle: '紧急闭馆通知', latestId: 10 },
      });
      afterStateEvt = {
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        popTitle: popTitle.textContent,
        popSub: popSub.textContent,
        aria: btn.getAttribute('aria-label'),
        unread: btn.getAttribute('data-unread'),
        total: btn.getAttribute('data-total'),
        seq: btn.getAttribute('data-latest-seq'),
        isUnread: btn.classList.contains('is-unread'),
      };
      popClose.click();
      afterPopClose = { popHidden: pop.hidden, dotHidden: dot.hidden };
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 1, totalCount: 10, latestSeq: 16, hasNew: true, latestTitle: '系统恢复通知', latestId: 10 },
      });
      popOpen.click();
      await flush();
    },
  });

  // 6) Cross-tab storage sync: lower seq keeps dot & popover, >= latestSeq clears both
  let afterLowerSeq = null;
  const storageSync = await runScenario({
    unread: 2,
    total: 5,
    latestSeq: 7,
    storage: seenTodayStorage(),
    run: async ({ dot, pop, btn, storage }) => {
      storage['library_dashboard_ann_read_seq_v1:lib_zhang'] = '5';
      global.window.dispatchEvent({ type: 'storage', key: 'library_dashboard_ann_read_seq_v1:lib_zhang', newValue: '5' });
      afterLowerSeq = { dotHidden: dot.hidden, popHidden: pop.hidden, unread: btn.getAttribute('data-unread') };
      storage['library_dashboard_ann_read_seq_v1:lib_zhang'] = '7';
      global.window.dispatchEvent({ type: 'storage', key: 'library_dashboard_ann_read_seq_v1:lib_zhang', newValue: '7' });
    },
  });

  // 7) Error state + retry -> empty state
  let errSnapshot = null;
  const errorAndEmpty = await runScenario({
    storage: seenTodayStorage(),
    unread: 0,
    total: 0,
    latestSeq: 0,
    fetchHandlers: [
      { reject: 'network down' },
      { ok: true, status: 200, json: { items: [], total: 0, unread_count: 0, latest_seq: 0 } },
    ],
    run: async ({ btn, body, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const errStates = dlg.querySelectorAll('.ann-modal-state').map((p) => p.textContent);
      const retryBtn = dlg.querySelector('.ann-modal-error') && dlg.querySelector('.ann-modal-error').querySelector('button');
      errSnapshot = { errStates, retryText: retryBtn ? retryBtn.textContent : '' };
      retryBtn.click();
      await flush();
    },
  });

  const pinnedPage = [];
  for (let seq = 100; seq >= 1; seq--) {
    pinnedPage.push({
      announcement_id: seq,
      publish_seq: seq,
      title: '置顶公告 ' + seq,
      content: '分页正文',
      is_pinned: true,
      is_unread: true,
    });
  }
  let paginationState = null;
  const paginated = await runScenario({
    unread: 102,
    total: 102,
    latestSeq: 102,
    storage: seenTodayStorage(),
    fetchHandlers: [
      { ok: true, status: 200, json: { total: 102, unread_count: 102, latest_seq: 102, snapshot_seq: 101, next_cursor: '0:101:next:0:0:1:1', items: pinnedPage } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 100, unread_count: 2, latest_seq: 102, total: 102 } },
      { ok: true, status: 200, json: { total: 102, unread_count: 2, latest_seq: 102, snapshot_seq: 101, previous_cursor: '0:101:prev:0:0:1:1', items: [{ announcement_id: 101, publish_seq: 101, title: '较旧普通公告', content: '正文', is_pinned: false, is_unread: true }] } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 101, unread_count: 1, latest_seq: 102, total: 102 } },
      { ok: true, status: 200, json: { total: 102, unread_count: 1, latest_seq: 102, snapshot_seq: 102, next_cursor: '0:102:next:0:0:1:1', items: pinnedPage.map((item) => Object.assign({}, item, { is_unread: false })) } },
      { ok: true, status: 200, json: { ok: true, last_read_seq: 101, unread_count: 1, latest_seq: 102, total: 102 } },
    ],
    run: async ({ btn, body, fetchCalls, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const nav = dlg.querySelector('.ann-modal-pagination');
      nav.children[1].click();
      await flush();
      paginationState = {
        olderUrl: fetchCalls[2].url,
        pageIds: dlg.querySelectorAll('.ann-modal-item').map((item) => item.getAttribute('data-ann-id')),
        refreshVisible: !nav.children[0].hidden,
        refreshLabel: nav.children[0].textContent,
      };
      nav.children[0].click();
      await flush();
    },
  });

  console.log(JSON.stringify({
    todayStr,
    absent,
    initialPopState,
    clickFlow,
    openState,
    dailyFirstVisit,
    dailySecondVisit,
    dailyZeroAnnouncements,
    loginAuto,
    queryAuto,
    customEvents,
    afterStateEvt,
    afterPopClose,
    storageSync,
    afterLowerSeq,
    errorAndEmpty,
    errSnapshot,
    paginationState,
    paginated,
  }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=ANNOUNCEMENT_MODAL_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # 1) Absent button does nothing
        absent = out["absent"]
        self.assertFalse(absent["hasDialog"])
        self.assertEqual(absent["fetchCalls"], [])
        self.assertEqual(absent["winListenerKeys"], [])
        self.assertEqual(absent["innerHtmlAssignments"], 0)

        # 2) Click open, XSS-safe render, mark read, localStorage sync, backdrop close
        self.assertFalse(out["initialPopState"]["hidden"])
        self.assertEqual(out["initialPopState"]["title"], "有新的公告")
        self.assertEqual(out["initialPopState"]["sub"], "点击查看最新公告")
        cf = out["clickFlow"]
        self.assertTrue(out["openState"]["open"])
        self.assertTrue(out["openState"]["popHidden"])

        # 2b) Daily first visit auto-opens once per calendar day (when total > 0)
        dfv = out["dailyFirstVisit"]
        self.assertTrue(dfv["dialogOpen"])
        self.assertTrue(dfv["popHidden"])
        self.assertEqual(
            dfv["storage"]["library_dashboard_ann_daily_shown_v1:lib_zhang"],
            out["todayStr"],
        )
        dsv = out["dailySecondVisit"]
        self.assertFalse(dsv["dialogOpen"])
        self.assertEqual(dsv["fetchCalls"], [])
        dza = out["dailyZeroAnnouncements"]
        self.assertFalse(dza["dialogOpen"])
        self.assertEqual(dza["fetchCalls"], [])
        self.assertTrue(cf["hasDialog"])
        self.assertFalse(cf["dialogOpen"])  # closed by backdrop click
        self.assertEqual(cf["btnFocused"], 1)  # focus restored to trigger button
        self.assertEqual(cf["dialogTitle"], "公告通知")
        self.assertEqual(cf["dialogMeta"], "1 条未读 · 共 2 条 · 按日期排序")
        self.assertEqual(cf["innerHtmlAssignments"], 0)

        self.assertEqual(len(cf["items"]), 2)
        pinned_it, plain_it = cf["items"]
        self.assertEqual(pinned_it["id"], "10")
        self.assertIn("ann-modal-item--pinned", pinned_it["cls"])
        self.assertIn("ann-modal-item--unread", pinned_it["cls"])
        self.assertTrue(pinned_it["open"])
        self.assertNotIn("ann-modal-item--read", pinned_it["cls"])
        self.assertEqual(pinned_it["badges"], ["置顶", "未读"])
        self.assertIn('<script>alert("xss")</script>', pinned_it["title"])
        self.assertIn("正文含 XSS：<script>", pinned_it["body"])
        self.assertEqual(pinned_it["meta"], "王主任 · 2026-12-01 10:00")
        self.assertNotIn("已修订重发", pinned_it["meta"])
        self.assertNotIn("重发于", pinned_it["meta"])

        self.assertEqual(plain_it["id"], "11")
        self.assertNotIn("ann-modal-item--pinned", plain_it["cls"])
        self.assertNotIn("ann-modal-item--unread", plain_it["cls"])
        self.assertFalse(plain_it["open"])
        self.assertIn("ann-modal-item--read", plain_it["cls"])
        self.assertEqual(plain_it["badges"], [])
        self.assertEqual(plain_it["meta"], "赵老师 · 2026-12-02 08:30")

        # Feed GET + read POST verified
        self.assertEqual(len(cf["fetchCalls"]), 2)
        self.assertEqual(cf["fetchCalls"][0]["url"], "/dashboard/announcements/feed")
        self.assertEqual(cf["fetchCalls"][0]["method"], "GET")
        self.assertEqual(cf["fetchCalls"][1]["url"], "/dashboard/announcements/read")
        self.assertEqual(cf["fetchCalls"][1]["method"], "POST")
        self.assertEqual(cf["fetchCalls"][1]["opts"]["body"], "publish_seqs=8%2C7")
        self.assertEqual(
            cf["fetchCalls"][1]["opts"]["headers"]["Content-Type"],
            "application/x-www-form-urlencoded;charset=UTF-8",
        )
        # Dot cleared & localStorage written
        self.assertTrue(cf["dotHidden"])
        self.assertEqual(cf["btnUnread"], "0")
        self.assertFalse(cf["btnIsUnread"])
        self.assertEqual(cf["btnAria"], "查看公告")
        self.assertEqual(cf["storage"]["library_dashboard_ann_read_seq_v1:lib_zhang"], "9")

        # 3) Login auto-open + URL replaceState + hash focus
        la = out["loginAuto"]
        self.assertTrue(la["dialogOpen"])
        self.assertEqual(la["replaceCalls"], ["/dashboard/librarian?view=cases#announcement-11"])
        self.assertFalse(la["items"][0]["focused"])
        self.assertTrue(la["items"][1]["focused"])
        self.assertEqual(la["items"][1]["scrolled"], {"block": "nearest"})

        # 4) ?announcements=open triggers open and cleans URL
        qa = out["queryAuto"]
        self.assertTrue(qa["dialogOpen"])
        self.assertEqual(qa["replaceCalls"], ["/dashboard/librarian"])
        self.assertEqual(len(qa["fetchCalls"]), 1)  # unread_count=0 -> no POST /read

        # 5) Custom events + popover reminder box
        ase = out["afterStateEvt"]
        self.assertFalse(ase["dotHidden"])
        self.assertFalse(ase["popHidden"])
        self.assertEqual(ase["popTitle"], "有 4 条新公告")
        self.assertEqual(ase["popSub"], "紧急闭馆通知")
        self.assertTrue(ase["isUnread"])
        self.assertEqual(ase["unread"], "4")
        self.assertEqual(ase["total"], "10")
        self.assertEqual(ase["seq"], "15")
        self.assertEqual(ase["aria"], "查看公告（4 条未读）")
        self.assertTrue(out["afterPopClose"]["popHidden"])
        self.assertFalse(out["afterPopClose"]["dotHidden"])
        ce = out["customEvents"]
        self.assertTrue(ce["dialogOpen"])
        self.assertTrue(ce["popHidden"])
        self.assertTrue(ce["items"][0]["focused"])
        self.assertEqual(ce["items"][0]["scrolled"], {"block": "nearest"})

        # 6) Cross-tab storage sync
        self.assertFalse(out["afterLowerSeq"]["dotHidden"])
        self.assertFalse(out["afterLowerSeq"]["popHidden"])
        self.assertEqual(out["afterLowerSeq"]["unread"], "2")
        ss = out["storageSync"]
        self.assertTrue(ss["dotHidden"])
        self.assertTrue(ss["popHidden"])
        self.assertEqual(ss["btnUnread"], "0")
        self.assertFalse(ss["btnIsUnread"])
        self.assertEqual(ss["btnAria"], "查看公告")

        # 7) Fetch error + retry -> empty state
        self.assertEqual(out["errSnapshot"]["errStates"], ["公告加载失败，请稍后重试。"])
        self.assertEqual(out["errSnapshot"]["retryText"], "重新加载")
        ee = out["errorAndEmpty"]
        self.assertEqual(ee["states"], ["管理员暂未发布公告。"])
        self.assertEqual(ee["dialogMeta"], "共 0 条 · 按日期排序")
        self.assertEqual(len(ee["fetchCalls"]), 2)
        pagination = out["paginated"]
        self.assertEqual([item["id"] for item in pagination["items"]], [str(seq) for seq in range(100, 0, -1)])
        self.assertIn("/dashboard/announcements/feed?cursor=", out["paginationState"]["olderUrl"])
        self.assertEqual(out["paginationState"]["pageIds"], ["101"])
        self.assertTrue(out["paginationState"]["refreshVisible"])
        self.assertEqual(out["paginationState"]["refreshLabel"], "查看新公告")
        self.assertEqual(len(pagination["fetchCalls"]), 5)

    def test_modal_script_self_polls_without_notif_bar_and_defers_popover_while_open(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute ANNOUNCEMENT_MODAL_SCRIPT self-poll test")
        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function makeClassList(el) {
  return {
    add(...names) {
      const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
      names.forEach((n) => cur.add(n));
      el.className = Array.from(cur).join(' ');
    },
    remove(...names) {
      const cur = new Set(String(el.className || '').split(/\s+/).filter(Boolean));
      names.forEach((n) => cur.delete(n));
      el.className = Array.from(cur).join(' ');
    },
    contains(n) { return String(el.className || '').split(/\s+/).includes(n); },
    toggle(n, force) {
      const on = force === undefined ? !this.contains(n) : Boolean(force);
      if (on) this.add(n); else this.remove(n);
      return on;
    },
  };
}

function mkNode(tag, attrs) {
  const listeners = {};
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    attributes: Object.assign({}, attrs || {}),
    dataset: {},
    children: [],
    parentNode: null,
    id: (attrs && attrs.id) || '',
    className: (attrs && attrs.class) || '',
    textContent: '',
    title: '',
    hidden: Boolean(attrs && 'hidden' in attrs),
    open: false,
    get firstChild() { return this.children[0] || null; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'open') this.open = true; },
    removeAttribute(k) { delete this.attributes[k]; if (k === 'open') this.open = false; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload) { (listeners[ev] || []).forEach((fn) => fn(payload || { target: this })); },
    click() { this.dispatch('click', { target: this, preventDefault() {} }); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; },
    showModal() { this.open = true; this.attributes.open = ''; },
    close() { this.open = false; delete this.attributes.open; this.dispatch('close', { target: this }); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          const match = sel.startsWith('.') ? ch.classList.contains(sel.slice(1)) : (sel.startsWith('#') ? ch.id === sel.slice(1) : ch.tagName.toLowerCase() === sel.toLowerCase());
          if (match) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
  };
  node.classList = makeClassList(node);
  return node;
}

const nowDate = new Date();
const todayStr = String(nowDate.getFullYear()) + '-' + String(nowDate.getMonth() + 1).padStart(2, '0') + '-' + String(nowDate.getDate()).padStart(2, '0');

async function runCase(opts) {
  let fakeNow = 200000;
  const origNow = Date.now;
  Date.now = () => fakeNow;

  const body = mkNode('body');
  const btn = mkNode('button', {
    id: 'dashboard-ann-btn',
    class: 'ann-bell-btn',
    'data-feed-url': '/dashboard/announcements/feed',
    'data-read-url': '/dashboard/announcements/read',
    'data-status-url': '/dashboard/announcements/status',
    'data-unread': '0',
    'data-total': '1',
    'data-latest-seq': '1',
    'data-auto-open': '0',
    'data-user': 'lib_draft',
  });
  btn.focus = () => {};
  const dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot', hidden: '' });
  const pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover', hidden: '' });
  const popOpen = mkNode('button', { id: 'dashboard-ann-popover-open' });
  const popTitle = mkNode('span', { id: 'dashboard-ann-popover-title' });
  const popSub = mkNode('span', { id: 'dashboard-ann-popover-sub' });
  const popClose = mkNode('button', { id: 'dashboard-ann-popover-close' });
  popOpen.appendChild(popTitle); popOpen.appendChild(popSub);
  pop.appendChild(popOpen); pop.appendChild(popClose);
  body.appendChild(btn); body.appendChild(pop);
  const elems = {
    'dashboard-ann-btn': btn,
    'dashboard-ann-dot': dot,
    'dashboard-ann-popover': pop,
    'dashboard-ann-popover-open': popOpen,
    'dashboard-ann-popover-title': popTitle,
    'dashboard-ann-popover-sub': popSub,
    'dashboard-ann-popover-close': popClose,
  };
  if (opts.hasNotifBar) elems['dashboard-notif-bar'] = mkNode('div', { id: 'dashboard-notif-bar' });

  const storage = { 'library_dashboard_ann_daily_shown_v1:lib_draft': todayStr };
  const winListeners = {};
  const docListeners = {};
  const fetchCalls = [];
  let timerFn = null;
  let timerMs = null;

  global.AbortController = function() { this.signal = { aborted: false }; this.abort = () => {}; };
  global.window = {
    AbortController: global.AbortController,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
    },
    location: { href: 'https://dashboard.example/dashboard/presets', pathname: '/dashboard/presets', search: '', hash: '' },
    history: { replaceState() {} },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
  };
  global.document = {
    body,
    hidden: false,
    contains() { return true; },
    getElementById(id) { return elems[id] || body.querySelector('#' + id); },
    createElement(tag) { return mkNode(tag); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = (fn, ms) => { timerFn = fn; timerMs = ms; return 1; };
  global.clearTimeout = () => {};
  let fIdx = 0;
  const responses = opts.responses || [];
  global.fetch = (url) => {
    fetchCalls.push(url);
    const resp = responses[fIdx++] || { total: 1, unread_count: 0, latest_seq: 1, latest_id: null, latest_title: '' };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(resp) });
  };

  eval(scriptSrc);
  async function flush() { for (let i = 0; i < 16; i++) await Promise.resolve(); }
  await flush();

  const res = await opts.run({
    btn, dot, pop, popTitle, popSub, body, storage, fetchCalls, winListeners, docListeners,
    getTimer: () => ({ fn: timerFn, ms: timerMs }),
    advanceNow: (ms) => { fakeNow += ms; },
    flush,
  });
  Date.now = origNow;
  return res;
}

(async () => {
  // Case 1: No #dashboard-notif-bar -> self-polls /dashboard/announcements/status on 5s timer & window.focus!
  const noNotifBar = await runCase({
    hasNotifBar: false,
    responses: [
      { total: 2, unread_count: 1, latest_seq: 2, latest_id: 22, latest_title: '编目部新规通知' },
      { total: 3, unread_count: 2, latest_seq: 3, latest_id: 33, latest_title: '二次窗口聚焦检测' },
    ],
    run: async ({ dot, pop, popTitle, popSub, fetchCalls, winListeners, getTimer, advanceNow, flush }) => {
      const firstTimer = getTimer();
      const beforePollDot = dot.hidden;
      if (firstTimer.fn) firstTimer.fn();
      await flush();
      const afterTimer = {
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        popTitle: popTitle.textContent,
        popSub: popSub.textContent,
        urls: fetchCalls.slice(),
      };
      advanceNow(2000);
      (winListeners['focus'] || []).forEach((fn) => fn());
      await flush();
      return {
        firstTimerMs: firstTimer.ms,
        beforePollDot,
        afterTimer,
        afterFocus: {
          dotHidden: dot.hidden,
          popHidden: pop.hidden,
          popTitle: popTitle.textContent,
          popSub: popSub.textContent,
          urls: fetchCalls.slice(),
        },
      };
    },
  });

  // Case 2: New announcement arrives while modal is open -> closing modal displays pending popover!
  const whileOpen = await runCase({
    hasNotifBar: true,
    responses: [
      { total: 1, unread_count: 0, latest_seq: 1, items: [{ announcement_id: 1, publish_seq: 1, title: '旧公告', content: '旧内容', is_pinned: false, is_unread: false, sender_name: '管理员', published_at_utc8: '2026-12-05 10:00' }] },
    ],
    run: async ({ btn, dot, pop, popTitle, popSub, body, winListeners, flush }) => {
      btn.click();
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      // New announcement arrives while modal is open
      global.window.dispatchEvent({
        type: 'dashboard:announcement-state',
        detail: { unreadCount: 1, totalCount: 2, latestSeq: 2, hasNew: true, latestTitle: '弹窗期间新公告', latestId: 2 },
      });
      const duringOpen = { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden };
      dlg.close();
      const afterClose = { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden, popTitle: popTitle.textContent, popSub: popSub.textContent };
      return { duringOpen, afterClose };
    },
  });

  // Case 3: Cross-tab state sync via localStorage updates inactive/active sibling tab immediately!
  const crossTab = await runCase({
    hasNotifBar: true,
    run: async ({ dot, pop, popTitle, popSub, storage, winListeners }) => {
      const key = 'library_dashboard_ann_state_v1:lib_draft';
      const val = JSON.stringify({ unreadCount: 1, totalCount: 2, latestSeq: 2, latestTitle: '跨标签即时弹窗', latestId: 99 });
      storage[key] = val;
      global.window.dispatchEvent({ type: 'storage', key, newValue: val });
      return { dotHidden: dot.hidden, popHidden: pop.hidden, popTitle: popTitle.textContent, popSub: popSub.textContent };
    },
  });

  console.log(JSON.stringify({ noNotifBar, whileOpen, crossTab }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=ANNOUNCEMENT_MODAL_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        nb = out["noNotifBar"]
        self.assertEqual(nb["firstTimerMs"], 5000)
        self.assertTrue(nb["beforePollDot"])
        self.assertFalse(nb["afterTimer"]["dotHidden"])
        self.assertFalse(nb["afterTimer"]["popHidden"])
        self.assertEqual(nb["afterTimer"]["popTitle"], "有新的公告")
        self.assertEqual(nb["afterTimer"]["popSub"], "编目部新规通知")
        self.assertEqual(nb["afterTimer"]["urls"], ["/dashboard/announcements/status"])
        self.assertEqual(nb["afterFocus"]["popTitle"], "有 2 条新公告")
        self.assertEqual(nb["afterFocus"]["popSub"], "二次窗口聚焦检测")
        self.assertEqual(nb["afterFocus"]["urls"], ["/dashboard/announcements/status", "/dashboard/announcements/status"])

        wo = out["whileOpen"]
        self.assertTrue(wo["duringOpen"]["dlgOpen"])
        self.assertFalse(wo["duringOpen"]["dotHidden"])
        self.assertTrue(wo["duringOpen"]["popHidden"])
        self.assertFalse(wo["afterClose"]["dlgOpen"])
        self.assertFalse(wo["afterClose"]["popHidden"])
        self.assertEqual(wo["afterClose"]["popTitle"], "有新的公告")
        self.assertEqual(wo["afterClose"]["popSub"], "弹窗期间新公告")

        ct = out["crossTab"]
        self.assertFalse(ct["dotHidden"])
        self.assertFalse(ct["popHidden"])
        self.assertEqual(ct["popTitle"], "有新的公告")
        self.assertEqual(ct["popSub"], "跨标签即时弹窗")

    def test_closing_opened_announcement_never_resurrects_dot_or_popover_on_stale_polls(self) -> None:
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute announcement read-sync regression tests")

        harness = r"""
const payload = JSON.parse(require('fs').readFileSync(0, 'utf8'));

function makeClassList(el) {
  return {
    add(...names) { const s = new Set(String(el.className || '').split(/\s+/).filter(Boolean)); names.forEach((n) => s.add(n)); el.className = [...s].join(' '); },
    remove(...names) { const s = new Set(String(el.className || '').split(/\s+/).filter(Boolean)); names.forEach((n) => s.delete(n)); el.className = [...s].join(' '); },
    contains(n) { return String(el.className || '').split(/\s+/).includes(n); },
    toggle(n, f) { const on = f === undefined ? !this.contains(n) : Boolean(f); if (on) this.add(n); else this.remove(n); return on; },
  };
}

function mkNode(tag, attrs) {
  const listeners = {};
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    attributes: Object.assign({}, attrs || {}),
    dataset: {}, children: [], parentNode: null,
    id: (attrs && attrs.id) || '', className: (attrs && attrs.class) || '',
    textContent: '', title: '', hidden: Boolean(attrs && 'hidden' in attrs), open: false,
    get firstChild() { return this.children[0] || null; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'open') this.open = true; },
    removeAttribute(k) { delete this.attributes[k]; if (k === 'open') this.open = false; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, p) { (listeners[ev] || []).forEach((fn) => fn(p || { target: this, preventDefault() {} })); },
    click() { this.dispatch('click', { target: this, preventDefault() {} }); },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; },
    showModal() { this.open = true; this.attributes.open = ''; },
    close() { this.open = false; delete this.attributes.open; this.dispatch('close', { target: this }); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        for (const ch of n.children) {
          const m = sel.startsWith('.') ? ch.classList.contains(sel.slice(1)) : (sel.startsWith('#') ? ch.id === sel.slice(1) : ch.tagName.toLowerCase() === sel.toLowerCase());
          if (m) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
  };
  node.classList = makeClassList(node);
  return node;
}

async function runCombined(opts) {
  const storage = Object.assign({}, opts.storage || {});
  const session = opts.session || new Map();
  const body = mkNode('body');
  const bar = mkNode('div', { id: 'dashboard-notif-bar', 'data-poll-url': '/dashboard/notifications/poll', 'data-initial-open': '0', 'data-initial-emergency': '0' });
  const toasts = mkNode('div', { id: 'dashboard-notif-toasts' });
  const btn = mkNode('button', {
    id: 'dashboard-ann-btn', class: opts.unread > 0 ? 'ann-bell-btn is-unread' : 'ann-bell-btn',
    'data-feed-url': '/dashboard/announcements/feed', 'data-read-url': '/dashboard/announcements/read',
    'data-status-url': '/dashboard/announcements/status',
    'data-unread': String(opts.unread || 0), 'data-total': String(opts.total || 1),
    'data-latest-seq': String(opts.latestSeq || 5), 'data-auto-open': opts.autoOpen ? '1' : '0',
    'data-user': opts.user || 'lib_alice',
  });
  btn.focus = () => {};
  const dot = mkNode('span', { id: 'dashboard-ann-dot', class: 'ann-bell-dot' });
  dot.hidden = !(opts.unread > 0);
  const pop = mkNode('div', { id: 'dashboard-ann-popover', class: 'ann-bell-popover', hidden: '' });
  const popOpen = mkNode('button', { id: 'dashboard-ann-popover-open' });
  const popTitle = mkNode('span', { id: 'dashboard-ann-popover-title' });
  const popSub = mkNode('span', { id: 'dashboard-ann-popover-sub' });
  const popClose = mkNode('button', { id: 'dashboard-ann-popover-close' });
  popOpen.appendChild(popTitle); popOpen.appendChild(popSub);
  pop.appendChild(popOpen); pop.appendChild(popClose);
  body.appendChild(bar); body.appendChild(toasts); body.appendChild(btn); body.appendChild(pop);
  const elems = {
    'dashboard-notif-bar': bar, 'dashboard-notif-toasts': toasts,
    'dashboard-ann-btn': btn, 'dashboard-ann-dot': dot,
    'dashboard-ann-popover': pop, 'dashboard-ann-popover-open': popOpen,
    'dashboard-ann-popover-title': popTitle, 'dashboard-ann-popover-sub': popSub,
    'dashboard-ann-popover-close': popClose,
  };
  const winListeners = {}, docListeners = {};
  global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
  global.AbortController = function() { this.signal = { aborted: false }; this.abort = () => { this.signal.aborted = true; }; };
  global.window = {
    AbortController: global.AbortController,
    CustomEvent: global.CustomEvent,
    isSecureContext: true,
    sessionStorage: {
      getItem: (key) => session.get(key) || null,
      setItem: (key, value) => session.set(key, value),
      removeItem: (key) => session.delete(key),
    },
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
      setItem(k, v) { storage[k] = String(v); },
      removeItem(k) { delete storage[k]; },
    },
    location: { href: 'https://dashboard.example/dashboard/librarian', pathname: '/dashboard/librarian', search: '', hash: '' },
    history: { replaceState() {} },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    dispatchEvent(ev) { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
  };
  global.document = {
    body, hidden: false, title: '工作台',
    contains() { return true; },
    getElementById(id) { return elems[id] || body.querySelector('#' + id); },
    querySelector() { return null; },
    createElement(tag) { return mkNode(tag); },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  const pendingFetches = [];
  global.fetch = (url, fetchOpts) => new Promise((resolve, reject) => {
    pendingFetches.push({ url, method: (fetchOpts && fetchOpts.method) || 'GET', opts: fetchOpts || {}, resolve, reject });
  });

  eval(payload.notif);
  eval(payload.ann);

  const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
  return await opts.run({ btn, dot, pop, popOpen, popTitle, popSub, body, storage, pendingFetches, winListeners, flush });
}

(async () => {
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const seenAlice = { 'library_dashboard_ann_daily_shown_v1:lib_alice': today };

  // 1) Page-load auto-open where initial /notifications/poll resolves AFTER /feed + POST /read with stale unread_count=1
  const autoOpenStalePoll = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '4' }, seenAlice),
    run: async ({ btn, dot, pop, body, storage, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_has_more: false,
        announcement_items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content_preview: '内容', published_hm: '09:00' }],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return {
        dlgOpen: dlg.open,
        dotHidden: dot.hidden,
        popHidden: pop.hidden,
        btnUnread: btn.getAttribute('data-unread'),
        btnIsUnread: btn.classList.contains('is-unread'),
        sharedState: JSON.parse(storage['library_dashboard_ann_state_v1:lib_alice'] || '{}'),
      };
    },
  });

  // 2) Focus+click collision (clicking popover in unfocused window or desktop notification click)
  const focusClickRace = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, popOpen, body, pendingFetches, winListeners, flush }) => {
      pendingFetches.shift().resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const origNow = Date.now;
      Date.now = () => origNow() + 3000;
      (winListeners['focus'] || []).forEach((fn) => fn());
      popOpen.click();
      Date.now = origNow;
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return { dlgOpen: dlg.open, dotHidden: dot.hidden, popHidden: pop.hidden, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // 3) User closes modal while POST /read is still in flight (after poll already dispatched hasNew=true for same seq 5)
  const closeBeforeReadAck = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '4' }, seenAlice),
    run: async ({ dot, pop, body, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content_preview: '内容', published_hm: '09:00' }],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      const immediatelyOnClose = { dotHidden: dot.hidden, popHidden: pop.hidden };
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      return { immediatelyOnClose, afterAck: { dotHidden: dot.hidden, popHidden: pop.hidden }, keepalive: Boolean(readReq.opts.keepalive) };
    },
  });

  // 4) Cross-tab stale STATE_KEY echo + sibling tab receiving READ_SEQ_KEY ignores subsequent stale poll
  const crossTabStale = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ dot, pop, storage, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      // Another tab marked seq 5 read
      const rKey = 'library_dashboard_ann_read_seq_v1:lib_alice';
      storage[rKey] = '5';
      global.window.dispatchEvent({ type: 'storage', key: rKey, newValue: '5' });
      // Then our own in-flight poll resolves with stale unread_count=1 for seq 5
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 5, announcement_items: [],
        announcement_unread_count: 1, announcement_total_count: 2,
        announcement_latest_id: 5, announcement_latest_title: '新公告',
      }) });
      await flush();
      // And a stale STATE_KEY broadcast for seq 5 also arrives
      const sKey = 'library_dashboard_ann_state_v1:lib_alice';
      const staleVal = JSON.stringify({ unreadCount: 1, totalCount: 2, latestSeq: 5, latestTitle: '新公告', latestId: 5 });
      storage[sKey] = staleVal;
      global.window.dispatchEvent({ type: 'storage', key: sKey, newValue: staleVal });
      await flush();
      return { dotHidden: dot.hidden, popHidden: pop.hidden };
    },
  });

  // 5) Paired positive check: genuinely newer announcement #6 arriving while modal is open for #5 STILL shows dot & popover on close!
  const newerWhileOpenPositive = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: true,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, popSub, body, pendingFetches, flush }) => {
      const pollReq = pendingFetches.find((f) => f.url.includes('/notifications/poll'));
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '旧公告5', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: true, status: 200, json: async () => ({ ok: true, last_read_seq: 5, unread_count: 0, latest_seq: 5 }) });
      await flush();
      // Brand new announcement #6 arrives while modal showing #5 is still open!
      pollReq.resolve({ ok: true, status: 200, json: async () => ({
        open_count: 0, emergency_count: 0, latest_id: 0, items: [],
        announcement_latest_seq: 6, announcement_has_more: false,
        announcement_items: [{ announcement_id: 6, publish_seq: 6, title: '更新公告6', content_preview: '新内容', published_hm: '09:05' }],
        announcement_unread_count: 1, announcement_total_count: 3,
        announcement_latest_id: 6, announcement_latest_title: '更新公告6',
      }) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      dlg.close();
      await flush();
      return { dotHidden: dot.hidden, popHidden: pop.hidden, popSub: popSub.textContent, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // 6) Paired positive check: failed POST /read restores red dot (does not falsely suppress unread)
  const interrupted = new Map();
  const failedReadRestoresDot = await runCombined({
    unread: 1, total: 2, latestSeq: 5, autoOpen: false,
    session: interrupted,
    storage: Object.assign({ library_dashboard_notif_announcement_cursor_v1: '5' }, seenAlice),
    run: async ({ btn, dot, pop, body, pendingFetches, flush }) => {
      pendingFetches.shift().resolve({ ok: true, status: 200, json: async () => ({ open_count: 0, emergency_count: 0, latest_id: 0, items: [], announcement_latest_seq: 5, announcement_items: [], announcement_unread_count: 1, announcement_total_count: 2 }) });
      await flush();
      btn.click();
      const feedReq = pendingFetches.find((f) => f.url.includes('/announcements/feed'));
      feedReq.resolve({ ok: true, status: 200, json: async () => ({ total: 2, unread_count: 1, latest_seq: 5, items: [{ announcement_id: 5, publish_seq: 5, title: '新公告', content: '内容', is_unread: true }] }) });
      await flush();
      const readReq = pendingFetches.find((f) => f.url.includes('/announcements/read'));
      readReq.resolve({ ok: false, status: 500, json: async () => ({}) });
      await flush();
      const dlg = body.querySelector('#dashboard-ann-dialog');
      const failure = dlg.querySelector('.ann-modal-meta').textContent;
      dlg.close();
      await flush();
      return { failure, dotHidden: dot.hidden, popHidden: pop.hidden, btnUnread: btn.getAttribute('data-unread') };
    },
  });

  // Refresh a real failed receipt. Never confirm a different account or a later publication.
  const refresh = (user, session, latestSeq) => runCombined({
    user, unread: 1, latestSeq, session,
    storage: { ['library_dashboard_ann_daily_shown_v1:' + user]: today },
    run: async ({ dot, pop, popSub, pendingFetches, flush }) => {
      const req = pendingFetches.find((f) => f.url.endsWith('/announcements/read'));
      const popupBeforeReply = !pop.hidden;
      if (req) {
        req.resolve({ ok: true, json: async () => ({ ok: true, last_read_seq: 5, latest_seq: latestSeq,
          unread_count: latestSeq > 5 ? 1 : 0, latest_title: '重新发布' }) });
        await flush();
      }
      return { body: req && req.opts.body, popupBeforeReply, dot: !dot.hidden, popup: !pop.hidden, title: popSub.textContent };
    },
  });
  const otherAccount = await refresh('lib_bob', interrupted, 5);
  const resent = await refresh('lib_alice', new Map(interrupted), 6);
  const recovered = await refresh('lib_alice', interrupted, 5);
  const later = await refresh('lib_alice', interrupted, 6);

  console.log(JSON.stringify({
    otherAccount, resent, recovered, later,
    autoOpenStalePoll,
    focusClickRace,
    closeBeforeReadAck,
    crossTabStale,
    newerWhileOpenPositive,
    failedReadRestoresDot,
  }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=json.dumps({"notif": NOTIFICATION_SCRIPT, "ann": ANNOUNCEMENT_MODAL_SCRIPT}),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        r1 = out["autoOpenStalePoll"]
        self.assertFalse(r1["dlgOpen"])
        self.assertTrue(r1["dotHidden"])
        self.assertTrue(r1["popHidden"])
        self.assertEqual(r1["btnUnread"], "0")
        self.assertFalse(r1["btnIsUnread"])
        self.assertEqual(r1["sharedState"].get("unreadCount"), 0)

        r2 = out["focusClickRace"]
        self.assertFalse(r2["dlgOpen"])
        self.assertTrue(r2["dotHidden"])
        self.assertTrue(r2["popHidden"])
        self.assertEqual(r2["btnUnread"], "0")

        r3 = out["closeBeforeReadAck"]
        self.assertTrue(r3["immediatelyOnClose"]["dotHidden"])
        self.assertTrue(r3["immediatelyOnClose"]["popHidden"])
        self.assertTrue(r3["afterAck"]["dotHidden"])
        self.assertTrue(r3["afterAck"]["popHidden"])
        self.assertTrue(r3["keepalive"])

        r4 = out["crossTabStale"]
        self.assertTrue(r4["dotHidden"])
        self.assertTrue(r4["popHidden"])

        r5 = out["newerWhileOpenPositive"]
        self.assertFalse(r5["dotHidden"])
        self.assertFalse(r5["popHidden"])
        self.assertEqual(r5["popSub"], "更新公告6")
        self.assertEqual(r5["btnUnread"], "1")

        r6 = out["failedReadRestoresDot"]
        self.assertFalse(r6["dotHidden"])
        self.assertTrue(r6["popHidden"])
        self.assertEqual(r6["btnUnread"], "1")
        self.assertIn("已读状态未保存", r6["failure"])
        self.assertNotIn("body", out["otherAccount"])
        self.assertTrue(out["otherAccount"]["popup"])
        self.assertEqual(out["recovered"]["body"], "publish_seqs=5")
        self.assertFalse(out["recovered"]["popupBeforeReply"])
        self.assertFalse(out["recovered"]["dot"])
        self.assertFalse(out["recovered"]["popup"])
        self.assertEqual(out["resent"]["body"], "publish_seqs=5")
        self.assertTrue(out["resent"]["popup"])
        self.assertEqual(out["resent"]["title"], "重新发布")
        self.assertNotIn("body", out["later"])
        self.assertTrue(out["later"]["popup"])


class AnnouncementsCssCraftTests(unittest.TestCase):
    def test_dashboard_css_follows_reading_room_craft_rules(self) -> None:
        css_path = Path(__file__).resolve().parents[1] / "docs" / "dashboard-demo" / "dashboard.css"
        css_text = css_path.read_text(encoding="utf-8")

        self.assertNotIn("pinned-board-strip", css_text)
        self.assertIn("html.theme-switching .ann-bell-btn", css_text)
        self.assertIn("html.theme-switching .ann-modal-dialog", css_text)
        self.assertIn("html.theme-switching .compact-item", css_text)

        marker = "Bulletin Board (Announcements)"
        self.assertIn(marker, css_text)
        ann_css = css_text.split(marker, 1)[1]
        # No one-sided left accent bar in bulletin board or modal styles
        self.assertNotIn("border-left:", ann_css)
        self.assertNotIn("border-left-width:", ann_css)
        self.assertIn("border: 1px solid var(--ochre-border);", ann_css)
        # Trigger icon, unread dot, top-right placement, and floating modal rules present
        self.assertIn(".ann-bell-btn", ann_css)
        self.assertIn(".ann-bell-dot", ann_css)
        self.assertIn(".workspace--has-ann", ann_css)
        self.assertIn(".ann-modal-dialog", ann_css)
        self.assertIn(".ann-modal-item--pinned", ann_css)
        self.assertIn(".ann-modal-item--unread", ann_css)
        self.assertIn(".ann-modal-item--read", ann_css)
        self.assertIn(".ann-modal-item.is-focused", ann_css)
        # Static modal heading uses serif; dynamic modal & admin titles use var(--font-sans)
        self.assertIn(".ann-modal-title", ann_css)
        self.assertIn("font-family: var(--font-serif);", ann_css)
        self.assertIn(".ann-modal-item-title", ann_css)
        self.assertIn(".ann-item-title", ann_css)
        self.assertIn("font-family: var(--font-sans);", ann_css)
        # Target ring & responsive breakpoints present
        self.assertIn(".ann-list .compact-item:target", ann_css)
        self.assertIn("@media (min-width: 901px)", ann_css)
        self.assertIn("@media (max-width: 900px)", ann_css)
        self.assertIn("@media (max-width: 640px)", ann_css)


if __name__ == "__main__":
    unittest.main()
