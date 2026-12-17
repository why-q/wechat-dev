"""Unit tests for the admin Runtime System Logs Reading Room SSR renderer, serializer, CSS, and JS."""

from __future__ import annotations

import json
import re
import unittest
from typing import Any

from support_backend.dashboard_logs import (
    LOGS_BASE_PATH,
    LOGS_EXPORT_PATH,
    LOGS_EXTRA_CSS,
    LOGS_FEED_PATH,
    LOGS_PURGE_PATH,
    LOGS_SCRIPT,
    build_log_export_filename,
    format_logs_export,
    render_admin_logs_page,
    serialize_log_item,
)
from support_backend.schema import SystemLogSnapshot


def _sample_rich_query_result() -> dict[str, Any]:
    return {
        "items": [
            SystemLogSnapshot(
                log_id=104,
                level="error",
                component="outbound",
                event="outbound.send_crashed",
                flow_stage="自动回复 → 微信出站失败",
                summary="微信客服消息发送异常：上游连接超时",
                detail={"errcode": -1, "attempt": 3, "retryable": False},
                seq=88,
                batch_id=18,
                case_id=7,
                reply_id=31,
                trace_id="batch:18",
                duration_ms=5012,
                created_at_epoch=1796100003.456,
                created_at_utc="2026-12-01T04:40:03+00:00",
            ),
            SystemLogSnapshot(
                log_id=103,
                level="warning",
                component="tier1",
                event="tier1.decision_timeout",
                flow_stage="Tier 1b 决策 → Tier 2 RAG 降级",
                summary="决策模型响应超时，已自动降级至 Tier 2 RAG",
                detail={"timeout_ms": 3000, "fallback": "tier2"},
                seq=88,
                batch_id=18,
                trace_id="batch:18",
                duration_ms=3005,
                created_at_epoch=1796100002.125,
                created_at_utc="2026-12-01T04:40:02+00:00",
            ),
            SystemLogSnapshot(
                log_id=102,
                level="info",
                component="tier2",
                event="tier2.rag_answered",
                flow_stage="Tier 1b 决策 → Tier 2 RAG",
                summary="Tier 2 RAG 检索命中 3 段馆藏规则并合成短答复",
                detail={"hits": 3, "top_score": 0.892, "doc": "0.借阅规则.md"},
                seq=88,
                batch_id=18,
                trace_id="batch:18",
                duration_ms=142,
                created_at_epoch=1796100001.089,
                created_at_utc="2026-12-01T04:40:01+00:00",
            ),
            SystemLogSnapshot(
                log_id=101,
                level="debug",
                component="custom_worker",
                event="debug.chunk_scores",
                flow_stage="Tier 2 检索 → 候选重排",
                summary="召回候选分块打分详情",
                detail={"chunks": [{"doc": "a.md", "score": 0.89}]},
                seq=88,
                batch_id=18,
                trace_id="custom-trace-xyz",
                duration_ms=12,
                created_at_epoch=1796100000.004,
                created_at_utc="2026-12-01T04:40:00+00:00",
            ),
        ],
        "total": 4,
        "counts_by_level": {
            "all": 4,
            "info": 1,
            "debug": 1,
            "warning": 1,
            "error": 1,
        },
        "counts_24h": {
            "all": 120,
            "info": 80,
            "debug": 30,
            "warning": 8,
            "error": 2,
        },
        "component_counts": {
            "outbound": 10,
            "tier1": 25,
            "tier2": 40,
            "custom_worker": 3,
        },
        "latest_log_id": 104,
        "has_more": False,
    }


class DashboardLogsRenderTests(unittest.TestCase):
    def test_empty_state_unfiltered_and_filtered(self) -> None:
        empty_res = {
            "items": [],
            "total": 0,
            "counts_by_level": {"all": 0, "info": 0, "debug": 0, "warning": 0, "error": 0},
            "counts_24h": {"all": 0, "info": 0, "debug": 0, "warning": 0, "error": 0},
            "component_counts": {},
            "latest_log_id": 0,
            "has_more": False,
        }
        html_plain = render_admin_logs_page(empty_res)
        self.assertIn('id="logs-empty"', html_plain)
        self.assertIn("暂无系统运行日志记录", html_plain)
        self.assertIn(f'href="{LOGS_BASE_PATH}"', html_plain)

        html_filtered = render_admin_logs_page(empty_res, level="error", q="不存在")
        self.assertIn("当前筛选条件下暂无匹配的运行日志", html_filtered)
        self.assertIn("重置全部筛选", html_filtered)

    def test_rich_four_level_render_kpis_tabs_flow_details_and_corr_chips(self) -> None:
        html_out = render_admin_logs_page(
            _sample_rich_query_result(),
            notice="已清理 5 条过期日志",
            notice_kind="success",
        )

        # Notice banner
        self.assertIn('class="form-notice"', html_out)
        self.assertIn("已清理 5 条过期日志", html_out)

        # 5 KPI level filter cards
        self.assertIn('class="logs-kpi-strip"', html_out)
        for label in (
            "全部日志",
            "INFO · 重要信息流",
            "DEBUG · 详细信息",
            "WARNING · 警告",
            "ERROR · 严重错误",
        ):
            self.assertIn(label, html_out)
        self.assertIn("近 24h 120 条", html_out)
        self.assertIn("近 24h 80 条", html_out)
        self.assertIn("近 24h 30 条", html_out)
        self.assertIn("近 24h 8 条", html_out)
        self.assertIn("近 24h 2 条", html_out)

        # Catalog-style underline tabs
        self.assertIn('class="view-tabs logs-level-tabs"', html_out)
        for tab_label in ("全部", "INFO 信息流", "DEBUG 详情", "WARNING 警告", "ERROR 严重错误"):
            self.assertIn(tab_label, html_out)

        # Extra component from DB present in select
        self.assertIn('<option value="custom_worker">custom_worker (3)</option>', html_out)
        self.assertIn('<option value="tier2">Tier 2 RAG (40)</option>', html_out)

        # All 4 entry classes and badges
        self.assertIn("log-entry--debug", html_out)
        self.assertIn("log-entry--info", html_out)
        self.assertIn("log-entry--warning", html_out)
        self.assertIn("log-entry--error", html_out)
        self.assertIn(">DEBUG</span>", html_out)
        self.assertIn(">INFO</span>", html_out)
        self.assertIn(">WARN</span>", html_out)
        self.assertIn(">ERROR</span>", html_out)

        # Flow stage pill, duration chip, event code, UTC+8 ms timestamp
        self.assertIn("Tier 1b 决策 → Tier 2 RAG", html_out)
        self.assertIn("142 ms", html_out)
        self.assertIn("5,012 ms", html_out)
        self.assertIn("tier2.rag_answered", html_out)
        self.assertIn("12-01 12:40:03.456", html_out)
        self.assertIn("12-01 12:40:00.004", html_out)

        # Clickable correlation chips pointing to order=asc trace
        self.assertIn('href="/dashboard/admin/logs?seq=88&amp;order=asc"', html_out)
        self.assertIn('href="/dashboard/admin/logs?batch_id=18&amp;order=asc"', html_out)
        self.assertIn('href="/dashboard/admin/logs?case_id=7&amp;order=asc"', html_out)
        self.assertIn('href="/dashboard/admin/logs?reply_id=31&amp;order=asc"', html_out)
        self.assertIn('href="/dashboard/admin/logs?trace_id=custom-trace-xyz&amp;order=asc"', html_out)

        # Expandable JSON details drawer with field count
        self.assertIn('class="log-detail-drawer"', html_out)
        self.assertIn("3 字段", html_out)
        self.assertIn('&quot;top_score&quot;: 0.892', html_out)

        # Action controls: live toggle (default OFF), expand-all, purge popover
        self.assertIn('id="logs-live-toggle"', html_out)
        self.assertIn('aria-pressed="false"', html_out)
        self.assertIn(f'data-feed-url="{LOGS_FEED_PATH}', html_out)
        self.assertIn('data-latest-id="104"', html_out)
        self.assertIn('id="logs-expand-all"', html_out)
        self.assertIn(f'action="{LOGS_PURGE_PATH}"', html_out)
        self.assertIn('name="action" value="expired"', html_out)
        self.assertIn('name="action" value="debug"', html_out)

    def test_trace_banner_rendering_and_order_toggle(self) -> None:
        html_desc = render_admin_logs_page(
            _sample_rich_query_result(),
            batch_id=18,
            order="desc",
        )
        self.assertIn('class="logs-trace-banner"', html_desc)
        self.assertIn("batch #18", html_desc)
        self.assertIn("建议按时间正序查看", html_desc)
        self.assertIn("切换时间正序", html_desc)
        self.assertIn("batch_id=18&amp;order=asc", html_desc)
        self.assertIn("清除追踪", html_desc)

        html_asc = render_admin_logs_page(
            _sample_rich_query_result(),
            seq=88,
            case_id=7,
            order="asc",
        )
        self.assertIn("seq #88", html_asc)
        self.assertIn("case #7", html_asc)
        self.assertIn("切换最新优先", html_asc)

    def test_kpi_links_preserve_active_filters_and_pagination(self) -> None:
        res = _sample_rich_query_result()
        res["total"] = 120
        res["has_more"] = True
        html_out = render_admin_logs_page(
            res,
            level="info",
            component="tier2",
            window="24h",
            q="借阅",
            page=2,
            page_size=50,
        )
        self.assertIn('class="logs-kpi logs-kpi--info logs-kpi--active"', html_out)
        self.assertIn("component=tier2", html_out)
        self.assertIn("window=24h", html_out)
        self.assertIn("第 2 / 3 页", html_out)
        self.assertIn("上一页", html_out)
        self.assertIn("下一页", html_out)
        self.assertIn("page=3", html_out)

    def test_xss_escaping_across_all_dynamic_fields(self) -> None:
        xss = '<script>alert("xss")</script>&"quoted"'
        res = {
            "items": [
                {
                    "log_id": 1,
                    "level": "error",
                    "component": f"comp_{xss}",
                    "event": f"evt.{xss}",
                    "flow_stage": f"A -> {xss}",
                    "summary": f"sum {xss}",
                    "detail": {f"k_{xss}": f"v_{xss}"},
                    "trace_id": f"tr_{xss}",
                    "duration_ms": 10,
                    "created_at_epoch": 1796100000.0,
                    "created_at_utc": f"2026-12-01T00:00:00Z{xss}",
                }
            ],
            "total": 1,
            "counts_by_level": {"all": 1, "info": 0, "debug": 0, "warning": 0, "error": 1},
            "counts_24h": {"all": 1, "info": 0, "debug": 0, "warning": 0, "error": 1},
            "component_counts": {f"comp_{xss}": 1},
            "latest_log_id": 1,
            "has_more": False,
        }
        html_out = render_admin_logs_page(
            res,
            q=xss,
            trace_id=f"tr_{xss}",
            notice=f"notice {xss}",
            notice_kind="error",
        )
        self.assertNotIn("<script>", html_out.lower())
        self.assertNotIn('alert("xss")', html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)

    def test_no_inline_event_handlers_or_raw_script_tags_in_html(self) -> None:
        html_out = render_admin_logs_page(
            _sample_rich_query_result(),
            batch_id=18,
            notice="ok",
        )
        self.assertNotRegex(html_out, re.compile(r"<\s*script\b", re.IGNORECASE))
        self.assertNotRegex(html_out, re.compile(r"\son[a-z]+\s*=", re.IGNORECASE))

    def test_logs_script_is_csp_safe_and_never_uses_inner_html(self) -> None:
        self.assertNotIn("innerHTML", LOGS_SCRIPT)
        self.assertNotIn("outerHTML", LOGS_SCRIPT)
        self.assertNotIn("insertAdjacentHTML", LOGS_SCRIPT)
        self.assertNotIn("eval(", LOGS_SCRIPT)
        self.assertNotIn("new Function", LOGS_SCRIPT)
        self.assertNotIn("document.write", LOGS_SCRIPT)
        self.assertIn("document.createElement", LOGS_SCRIPT)
        self.assertIn("textContent", LOGS_SCRIPT)
        self.assertIn("document.hidden", LOGS_SCRIPT)
        self.assertIn("logs-live-toggle", LOGS_SCRIPT)
        self.assertIn("logs-expand-all", LOGS_SCRIPT)
        self.assertIn("logs-search-input", LOGS_SCRIPT)

    def test_extra_css_uses_only_reading_room_tokens_and_zero_hardcoded_colors(self) -> None:
        for var_name in (
            "--surface",
            "--surface-tint",
            "--rule",
            "--ink",
            "--muted",
            "--teal",
            "--teal-soft",
            "--teal-border",
            "--green",
            "--ochre",
            "--ochre-soft",
            "--ochre-border",
            "--ochre-ink",
            "--rust",
            "--rust-soft",
            "--rust-border",
            "--rust-ink",
            "--font-serif",
        ):
            self.assertIn(f"var({var_name})", LOGS_EXTRA_CSS)

        self.assertNotRegex(LOGS_EXTRA_CSS, re.compile(r"#[0-9a-fA-F]{3,8}\b"))
        self.assertNotRegex(
            LOGS_EXTRA_CSS,
            re.compile(r"\b(?:rgba?|hsla?|oklch)\s*\(", re.IGNORECASE),
        )

    def test_serialize_log_item_json_safe(self) -> None:
        snap = _sample_rich_query_result()["items"][0]
        data = serialize_log_item(snap)
        encoded = json.dumps(data, ensure_ascii=False)
        decoded = json.loads(encoded)
        self.assertEqual(decoded["log_id"], 104)
        self.assertEqual(decoded["level"], "error")
        self.assertEqual(decoded["level_badge"], "ERROR")
        self.assertEqual(decoded["component_label"], "微信出站")
        self.assertEqual(decoded["time_utc8"], "12-01 12:40:03.456")
        self.assertEqual(decoded["detail_count"], 3)
        self.assertIn('"errcode": -1', decoded["detail_json"])

    def test_export_controls_links_and_formatters_jsonl_csv_txt_and_safety(self) -> None:
        import csv
        import io

        html_out = render_admin_logs_page(
            _sample_rich_query_result(),
            level="error",
            component="outbound",
            window="24h",
            q="超时",
            batch_id=18,
            order="asc",
            page=2,
            page_size=100,
        )
        # Export popover present with all 3 formats carrying active filters (without page/page_size)
        self.assertIn("导出日志", html_out)
        self.assertIn("导出链路", html_out)
        self.assertIn(f"{LOGS_EXPORT_PATH}?", html_out)
        self.assertIn("format=jsonl", html_out)
        self.assertIn("format=csv", html_out)
        self.assertIn("format=txt", html_out)
        self.assertIn("level=error", html_out)
        self.assertIn("component=outbound", html_out)
        self.assertIn("window=24h", html_out)
        self.assertIn("batch_id=18", html_out)

        # Filename sanitization strips unsafe chars / quotes / CR/LF
        fname = build_log_export_filename(
            fmt="csv",
            now_epoch=1796100003.456,
            level="error",
            component="tier2",
            trace_id='bad"\r\n../../etc/passwd',
        )
        self.assertTrue(fname.startswith("system-logs-20261201-124003-"))
        self.assertTrue(fname.endswith(".csv"))
        self.assertNotIn('"', fname)
        self.assertNotIn("\n", fname)
        self.assertNotIn("/", fname)
        self.assertNotIn("..", fname)

        # Formatters: JSONL, CSV (BOM + formula neutralization), TXT (single-line collapse)
        formula_item = SystemLogSnapshot(
            log_id=201,
            level="warning",
            component="relay",
            event="+cmd_inject",
            flow_stage="=1+1",
            summary="  =HYPERLINK(\"http://evil\")\n第二行",
            detail={"note": "@SUM(A1:A2)"},
            seq=9,
            batch_id=4,
            trace_id="-trace",
            duration_ms=25,
            created_at_epoch=1796100003.456,
            created_at_utc="2026-12-01T04:40:03+00:00",
        )
        items = [_sample_rich_query_result()["items"][0], formula_item]

        jsonl_text, jsonl_ct = format_logs_export(items, fmt="jsonl")
        self.assertEqual(jsonl_ct, "application/x-ndjson; charset=utf-8")
        jlines = [json.loads(line) for line in jsonl_text.splitlines()]
        self.assertEqual(len(jlines), 2)
        self.assertEqual(jlines[0]["log_id"], 104)
        self.assertEqual(jlines[0]["time_utc8"], "2026-12-01 12:40:03.456")
        self.assertEqual(jlines[0]["detail"]["errcode"], -1)

        csv_text, csv_ct = format_logs_export(items, fmt="csv")
        self.assertEqual(csv_ct, "text/csv; charset=utf-8")
        self.assertTrue(csv_text.startswith("\ufeff"))
        rows = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["log_id"], "104")
        self.assertEqual(rows[0]["component_label"], "微信出站")
        # Formula-injection prefixes neutralized with leading single quote
        self.assertTrue(rows[1]["event"].startswith("'+cmd_inject"))
        self.assertTrue(rows[1]["flow_stage"].startswith("'=1+1"))
        self.assertTrue(rows[1]["summary"].startswith("'=HYPERLINK"))
        self.assertTrue(rows[1]["trace_id"].startswith("'-trace"))

        txt_text, txt_ct = format_logs_export(items, fmt="txt")
        self.assertEqual(txt_ct, "text/plain; charset=utf-8")
        tlines = txt_text.splitlines()
        self.assertEqual(len(tlines), 2)
        self.assertIn("[2026-12-01 12:40:03.456] [ERROR] [outbound]", tlines[0])
        self.assertIn("outbound.send_crashed (5012ms)", tlines[0])
        self.assertIn("detail=", tlines[0])
        self.assertIn("第二行", tlines[1])

        with self.assertRaises(ValueError):
            format_logs_export(items, fmt="xml")

    def test_legacy_wechat_errors_do_not_export_provider_text(self) -> None:
        items = [
            {"event": "outbound.rejected", "detail": {"errcode": 45015, "errmsg": "reader-id-echo"}},
            {"event": "send_test.rejected", "detail": {"errcode": 48001, "errmsg": "request-id-echo"}},
            {"event": "outbound.failed", "detail": {"error_type": "RuntimeError", "error_msg": "exception-id-echo"}},
            {
                "event": "stdlib.relay_receiver",
                "summary": "Relay direct echo finished: seq=1 ok=false errcode=40003 errmsg=relay-id-echo duration_ms=12",
                "duration_ms": 12,
            },
            {
                "event": "stdlib.app",
                "summary": "WeChat delayed reply failed: mode=access_token_api errcode=45047 errmsg=app-id-echo",
            },
            {
                "event": "monitor.service_down",
                "summary": "服务监控检测到依赖不可用：wechat_api（wechat_errcode_monitor-id-echo）",
                "detail": {
                    "service_key": "wechat_api",
                    "error_code": "wechat_errcode_monitor-id-echo",
                    "summary": "invalid code monitor-id-echo",
                },
            },
        ]
        for fmt in ("jsonl", "csv", "txt"):
            with self.subTest(fmt=fmt):
                exported, _ = format_logs_export(items, fmt=fmt)
                self.assertNotIn("-id-echo", exported)
                for value in ("45015", "48001", "40003", "45047", "wechat_api_rejected", "invalid_errcode", "RuntimeError"):
                    self.assertIn(value, exported)

    def test_purge_popover_renders_custom_retention_policy(self) -> None:
        default_html = render_admin_logs_page(_sample_rich_query_result())
        self.assertIn("常规 7 天 / DEBUG 3 天", default_html)
        self.assertIn("50,000 条", default_html)

        custom_html = render_admin_logs_page(
            _sample_rich_query_result(),
            retention_seconds=30 * 86400.0,
            debug_retention_seconds=14 * 86400.0,
            max_rows=200_000,
        )
        self.assertIn("常规 30 天 / DEBUG 14 天", custom_html)
        self.assertIn("200,000 条", custom_html)
        self.assertNotIn("常规 7 天 / DEBUG 3 天", custom_html)

        subday_html = render_admin_logs_page(
            _sample_rich_query_result(),
            retention_seconds=12 * 3600.0,
            debug_retention_seconds=1800.0,
            max_rows=500,
        )
        self.assertIn("常规 12 小时 / DEBUG 30 分钟", subday_html)
        self.assertIn("500 条", subday_html)

    def test_logs_script_live_poll_burst_catches_up_without_skipping(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute LOGS_SCRIPT live poll test")

        chk = subprocess.run([node_bin, "--check"], input=LOGS_SCRIPT, text=True, capture_output=True)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function runScenario(opts) {
  const fetchedUrls = [];
  const scheduledDelays = [];
  let scheduledCallback = null;
  let respIdx = 0;

  function makeEl(tag, attrs) {
    const listeners = {};
    return {
      tag: tag || 'div',
      attributes: Object.assign({}, attrs || {}),
      children: [],
      textContent: '',
      hidden: false,
      open: false,
      className: '',
      classList: { toggle() {}, add() {}, remove() {} },
      get firstChild() { return this.children[0] || null; },
      get childNodes() { return this.children; },
      getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      trigger(ev) { (listeners[ev] || []).forEach((fn) => fn({})); },
      appendChild(c) { this.children.push(c); return c; },
      insertBefore(c, ref) {
        const idx = ref ? this.children.indexOf(ref) : -1;
        if (idx >= 0) this.children.splice(idx, 0, c);
        else this.children.push(c);
        return c;
      },
      querySelector(sel) {
        const m = /^\[data-log-id="(\d+)"\]$/.exec(sel || '');
        if (m) {
          return this.children.find((c) => c.getAttribute('data-log-id') === m[1]) || null;
        }
        return null;
      },
    };
  }

  const liveBtn = makeEl('button', {
    'data-feed-url': opts.feedUrl || '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': String(opts.initialLatestId),
    'data-order': opts.order || 'desc',
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch(url) {
      fetchedUrls.push(url);
      const payload = opts.responses[respIdx++];
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve(payload),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => {
    scheduledDelays.push(ms);
    scheduledCallback = fn;
    return scheduledDelays.length;
  };
  global.clearTimeout = () => {};

  eval(scriptSrc);

  return (async () => {
    liveBtn.trigger('click');
    for (let i = 0; i < 12; i++) await Promise.resolve();
    const afterFirstPollLatestId = liveBtn.getAttribute('data-latest-id');
    while (respIdx < opts.responses.length && scheduledCallback) {
      const fn = scheduledCallback;
      scheduledCallback = null;
      fn();
      for (let i = 0; i < 12; i++) await Promise.resolve();
    }
    return {
      fetchedUrls,
      scheduledDelays,
      afterFirstPollLatestId,
      finalLatestId: liveBtn.getAttribute('data-latest-id'),
      renderedIds: list.children.map((c) => parseInt(c.getAttribute('data-log-id'), 10)),
    };
  })();
}

function mkItems(start, end) {
  const out = [];
  for (let i = start; i <= end; i++) {
    out.push({
      log_id: i,
      level: 'info',
      level_badge: 'INFO',
      component: 'relay',
      component_label: '微信入站',
      event: 'evt.' + i,
      summary: 'log #' + i,
      time_utc8: '12-01 12:00:00.000',
      created_at_utc: '2026-12-01T04:00:00+00:00',
    });
  }
  return out;
}

(async () => {
  // 1. Burst of 80 logs (#101..#180) in desc view: page 1 returns 50 with has_more=true, latest_log_id=180
  const burstDesc = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    responses: [
      { latest_log_id: 180, has_more: true, total: 80, items: mkItems(101, 150) },
      { latest_log_id: 180, has_more: false, total: 30, items: mkItems(151, 180) },
    ],
  });

  // 2. Burst of 80 logs in asc view
  const burstAsc = await runScenario({
    initialLatestId: 100,
    order: 'asc',
    responses: [
      { latest_log_id: 180, has_more: true, total: 80, items: mkItems(101, 150) },
      { latest_log_id: 180, has_more: false, total: 30, items: mkItems(151, 180) },
    ],
  });

  // 3. Filtered view with no matching items and has_more=false -> advances to latest_log_id
  const filteredEmpty = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    feedUrl: '/dashboard/admin/logs/feed?level=error&order=asc',
    responses: [
      { latest_log_id: 240, has_more: false, total: 0, items: [] },
    ],
  });

  // 4. Defensive: has_more=true with empty items must neither skip cursor nor spin-loop
  const emptyHasMore = await runScenario({
    initialLatestId: 100,
    order: 'desc',
    responses: [
      { latest_log_id: 240, has_more: true, total: 10, items: [] },
    ],
  });

  console.log(JSON.stringify({ burstDesc, burstAsc, filteredEmpty, emptyHasMore }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=LOGS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # 1. Burst (desc): first poll stops at 150 (NOT 180), schedules fast catch-up, renders all 80 in desc order
        burst_desc = out["burstDesc"]
        self.assertEqual(burst_desc["afterFirstPollLatestId"], "150")
        self.assertEqual(
            burst_desc["fetchedUrls"],
            [
                "/dashboard/admin/logs/feed?order=asc&after_id=100",
                "/dashboard/admin/logs/feed?order=asc&after_id=150",
            ],
        )
        self.assertLess(burst_desc["scheduledDelays"][0], 5000)
        self.assertEqual(burst_desc["scheduledDelays"][1], 5000)
        self.assertEqual(burst_desc["finalLatestId"], "180")
        self.assertEqual(burst_desc["renderedIds"], list(range(180, 100, -1)))

        # 2. Burst (asc): renders all 80 in asc order
        burst_asc = out["burstAsc"]
        self.assertEqual(burst_asc["finalLatestId"], "180")
        self.assertEqual(burst_asc["renderedIds"], list(range(101, 181)))

        # 3. Filtered empty (!has_more): safe to fast-forward cursor to latest_log_id=240
        self.assertEqual(out["filteredEmpty"]["finalLatestId"], "240")
        self.assertEqual(out["filteredEmpty"]["scheduledDelays"], [5000])

        # 4. Defensive empty + has_more=true: does not skip cursor and waits full 5s
        self.assertEqual(out["emptyHasMore"]["finalLatestId"], "100")
        self.assertEqual(out["emptyHasMore"]["scheduledDelays"], [5000])

    def test_logs_script_pause_race_and_500_node_dom_cap(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to execute LOGS_SCRIPT tests")

        chk = subprocess.run([node_bin, "--check"], input=LOGS_SCRIPT, text=True, capture_output=True)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        harness = r"""
const fs = require('fs');
const scriptSrc = fs.readFileSync(0, 'utf8');

function makeEl(tag, attrs) {
  const listeners = {};
  return {
    tag: tag || 'div',
    attributes: Object.assign({}, attrs || {}),
    children: [],
    textContent: '',
    hidden: false,
    open: false,
    className: '',
    classList: { toggle() {}, add() {}, remove() {} },
    get firstChild() { return this.children[0] || null; },
    get lastChild() { return this.children[this.children.length - 1] || null; },
    get childNodes() { return this.children; },
    getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev) { (listeners[ev] || []).forEach((fn) => fn({})); },
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, c);
      else this.children.push(c);
      return c;
    },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      return c;
    },
    querySelector(sel) {
      const m = /^\[data-log-id="(\d+)"\]$/.exec(sel || '');
      if (m) {
        return this.children.find((c) => c.getAttribute('data-log-id') === m[1]) || null;
      }
      return null;
    },
  };
}

function mkItems(start, end) {
  const out = [];
  for (let i = start; i <= end; i++) {
    out.push({
      log_id: i,
      level: 'info',
      level_badge: 'INFO',
      component: 'relay',
      component_label: '微信入站',
      event: 'evt.' + i,
      summary: 'log #' + i,
      time_utc8: '12-01 12:00:00.000',
      created_at_utc: '2026-12-01T04:00:00+00:00',
    });
  }
  return out;
}

async function runPauseRace() {
  const scheduledDelays = [];
  let resolveFetch = null;
  let fetchCount = 0;

  const liveBtn = makeEl('button', {
    'data-feed-url': '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': '100',
    'data-order': 'desc',
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch() {
      fetchCount += 1;
      if (fetchCount === 1) {
        return new Promise((resolve) => { resolveFetch = resolve; });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ latest_log_id: 105, has_more: false, items: mkItems(101, 105) }),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = (fn, ms) => { scheduledDelays.push(ms); return scheduledDelays.length; };
  global.clearTimeout = () => {};

  eval(scriptSrc);

  // Start live polling -> fetch is now in flight
  liveBtn.trigger('click');
  // User clicks pause BEFORE the in-flight fetch resolves
  liveBtn.trigger('click');
  // Now resolve the stale in-flight fetch with new data
  resolveFetch({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ latest_log_id: 103, has_more: false, items: mkItems(101, 103) }),
  });
  for (let i = 0; i < 12; i++) await Promise.resolve();

  const afterPause = {
    childCount: list.children.length,
    latestId: liveBtn.getAttribute('data-latest-id'),
    statusText: statusEl.textContent,
    scheduledCount: scheduledDelays.length,
    ariaPressed: liveBtn.getAttribute('aria-pressed'),
  };

  // Resuming later must still work (inFlight reset in finally)
  liveBtn.trigger('click');
  for (let i = 0; i < 12; i++) await Promise.resolve();
  return {
    afterPause,
    afterResumeCount: list.children.length,
    afterResumeLatestId: liveBtn.getAttribute('data-latest-id'),
  };
}

async function runDomCap(order) {
  const liveBtn = makeEl('button', {
    'data-feed-url': '/dashboard/admin/logs/feed?order=asc',
    'data-latest-id': '490',
    'data-order': order,
    'aria-pressed': 'false',
  });
  const list = makeEl('ol');
  // Pre-seed 490 existing DOM items in matching order
  if (order === 'desc') {
    for (let i = 490; i >= 1; i--) {
      list.appendChild(makeEl('li', { 'data-log-id': String(i) }));
    }
  } else {
    for (let i = 1; i <= 490; i++) {
      list.appendChild(makeEl('li', { 'data-log-id': String(i) }));
    }
  }
  const emptyBox = makeEl('div');
  const statusEl = makeEl('span');
  const elements = {
    'logs-live-toggle': liveBtn,
    'logs-list': list,
    'logs-empty': emptyBox,
    'logs-live-status': statusEl,
  };

  global.window = {
    fetch() {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ latest_log_id: 520, has_more: false, items: mkItems(491, 520) }),
      });
    },
  };
  global.fetch = global.window.fetch;
  global.document = {
    hidden: false,
    activeElement: null,
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
  };
  global.setTimeout = () => 1;
  global.clearTimeout = () => {};

  eval(scriptSrc);
  liveBtn.trigger('click');
  for (let i = 0; i < 12; i++) await Promise.resolve();

  return {
    count: list.children.length,
    firstId: parseInt(list.firstChild.getAttribute('data-log-id'), 10),
    lastId: parseInt(list.lastChild.getAttribute('data-log-id'), 10),
  };
}

(async () => {
  const pauseRace = await runPauseRace();
  const capDesc = await runDomCap('desc');
  const capAsc = await runDomCap('asc');
  console.log(JSON.stringify({ pauseRace, capDesc, capAsc }));
})();
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            input=LOGS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout)

        # Pause race: stale response resolving after pause must NOT mutate DOM, cursor, status, or timer
        pr = out["pauseRace"]
        self.assertEqual(pr["afterPause"]["childCount"], 0)
        self.assertEqual(pr["afterPause"]["latestId"], "100")
        self.assertEqual(pr["afterPause"]["statusText"], "")
        self.assertEqual(pr["afterPause"]["scheduledCount"], 0)
        self.assertEqual(pr["afterPause"]["ariaPressed"], "false")
        # Resuming afterwards still fetches and renders cleanly
        self.assertEqual(pr["afterResumeCount"], 5)
        self.assertEqual(pr["afterResumeLatestId"], "105")

        # 500-node DOM cap in desc mode: keeps 500 newest (#520..#21), drops oldest (#1..#20)
        self.assertEqual(out["capDesc"], {"count": 500, "firstId": 520, "lastId": 21})

        # 500-node DOM cap in asc mode: keeps 500 newest (#21..#520), drops oldest (#1..#20)
        self.assertEqual(out["capAsc"], {"count": 500, "firstId": 21, "lastId": 520})


if __name__ == "__main__":
    unittest.main()
