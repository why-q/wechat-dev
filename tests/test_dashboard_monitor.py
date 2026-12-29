"""Unit tests for the admin Service & API Monitor Reading Room SSR renderer."""

from __future__ import annotations

from pathlib import Path
import re
import tempfile
import unittest
from support_backend import SupportStore
from support_backend.dashboard_monitor import (
    MONITOR_EXTRA_CSS,
    MONITOR_SCRIPT,
    PROBE_ACTION_PATH,
    render_admin_monitor_page,
    render_heartbeat_strip,
    render_latency_sparkline_svg,
)

if __package__:
    from tests._dashboard_monitor_fixtures import (
        _sample_rich_payload,
    )
else:
    from _dashboard_monitor_fixtures import (
        _sample_rich_payload,
    )

class DashboardMonitorRenderTests(unittest.TestCase):
    def test_full_render_with_rich_payload_all_statuses_and_empty_history(self) -> None:
        payload = _sample_rich_payload()
        html_out = render_admin_monitor_page(
            payload,
            notice="已完成一轮全量轻量探活",
            notice_kind="info",
        )

        # Notice & Hero
        self.assertIn('class="form-notice"', html_out)
        self.assertIn("已完成一轮全量轻量探活", html_out)
        self.assertIn("部分服务响应降级", html_out)
        self.assertIn("每 5 分钟自动轻量探活", html_out)
        self.assertIn("保留 14 天", html_out)
        self.assertIn("调度运行中", html_out)
        self.assertIn("11-30 15:30:00", html_out)

        # 4-card KPI strip
        self.assertIn('class="kpi-strip"', html_out)
        self.assertIn("24h 探活可用率", html_out)
        self.assertIn("98.4%", html_out)
        self.assertIn("5 / 8 正常", html_out)
        self.assertIn("312 ms", html_out)
        self.assertIn("近 24h 线上调用异常", html_out)
        self.assertIn("出站失败 2 · 路由降级 1 · 决策报错 3", html_out)

        # Grouped sections & all 4 statuses + unknown
        self.assertIn("外部 API 与网络服务", html_out)
        self.assertIn("本地核心组件与运行态", html_out)
        self.assertIn("monitor-card--ok", html_out)
        self.assertIn("monitor-card--degraded", html_out)
        self.assertIn("monitor-card--down", html_out)
        self.assertIn("monitor-card--unconfigured", html_out)
        self.assertIn("monitor-card--unknown", html_out)

        # Heartbeat strips and inline SVG sparklines (both populated & empty state)
        self.assertIn("monitor-hb-strip", html_out)
        self.assertIn("monitor-hb-bar--ok", html_out)
        self.assertIn("monitor-hb-bar--degraded", html_out)
        self.assertIn("monitor-hb-bar--down", html_out)
        self.assertIn("monitor-hb-bar--empty", html_out)
        self.assertIn('<svg class="monitor-spark', html_out)
        self.assertIn("monitor-spark--empty", html_out)
        self.assertIn("<polyline", html_out)

        # Recent checks table & filter bar
        self.assertIn('id="monitor-log-filter-bar"', html_out)
        self.assertIn('data-filter="all"', html_out)
        self.assertIn('data-filter="abnormal"', html_out)
        self.assertIn('class="monitor-log-row" data-abnormal="1"', html_out)
        self.assertIn('class="monitor-log-row" data-abnormal="0"', html_out)
        self.assertIn("HTTP 502", html_out)
        self.assertIn("HTTP_502", html_out)

    def test_unconfirmed_delivery_is_reported_as_an_anomaly_separate_from_failures(self) -> None:
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SupportStore(Path(temp_dir) / "monitor.sqlite")
            try:
                for status, at in (
                    ("unknown", now), ("failed", now - 86_401), ("unknown", now + 86_400),
                    ("sent", now), ("shadow", now), ("pending", now), ("sending", now), ("cancelled", now),
                ):
                    store.record_outbound_reply(
                        account_id="gh_acc", reader_id="o_test", trigger_kind="greeting", trigger_ref_id=None,
                        content="测试回复", delivery_mode="direct_https", status=status, now_epoch=at,
                    )

                payload = store.dashboard_service_monitor_snapshot([], now_epoch=now)
                analytics = store.dashboard_admin_analytics(now_epoch=now)
            finally:
                store.close()

        self.assertEqual(payload["runtime_errors_24h"]["outbound_failed_24h"], 0)
        self.assertEqual(payload["runtime_errors_24h"]["outbound_unknown_24h"], 1)
        self.assertEqual(payload["runtime_errors_24h"]["total_runtime_errors_24h"], 1)
        self.assertEqual(analytics["replies_today"], {
            "total": 6, "sent": 1, "failed": 0, "unknown": 1, "shadow": 1,
            "pending": 1, "sending": 1, "cancelled": 1,
        })
        self.assertEqual(analytics["replies_all"]["total"], 8)
        self.assertEqual(analytics["replies_all"]["unknown"], 2)

        self.assertIn("reply_failed", {alert["kind"] for alert in analytics["recent_alerts"]})
        unknown_alert = next(alert for alert in analytics["recent_alerts"] if alert["kind"] == "reply_unknown")
        self.assertEqual(unknown_alert["badge"], "发送结果未确认")
        html_out = render_admin_monitor_page(payload)
        self.assertIn('class="kpi-value kpi-value--warn">1</p>', html_out)
        self.assertIn("出站未确认 1（请核对微信端）", html_out)
        self.assertIn("出站失败 0", html_out)

    def test_empty_payload_and_no_checks_yet(self) -> None:
        html_out = render_admin_monitor_page(
            {
                "overall_status": "unknown",
                "poll_interval_seconds": 300,
                "retention_days": 14,
                "scheduler_running": False,
                "services": [],
                "recent_checks": [],
                "recent_incidents": [],
            }
        )
        self.assertIn("等待首次检测数据", html_out)
        self.assertIn("轮询未启用", html_out)
        self.assertIn("暂无探活记录", html_out)
        self.assertNotIn("<table", html_out)

    def test_hero_distinguishes_partial_probe_coverage_from_unconfigured(self) -> None:
        partial = render_admin_monitor_page({
            "overall_status": "unknown",
            "summary_counts": {"configured": 3, "ok": 1, "unknown": 2, "unconfigured": 5},
        })
        self.assertIn('class="monitor-hero-title">部分已配置服务尚未检测</h2>', partial)

        unconfigured = render_admin_monitor_page({
            "overall_status": "unknown",
            "summary_counts": {"configured": 0, "unknown": 0, "unconfigured": 8},
        })
        self.assertIn('class="monitor-hero-title">暂无已配置服务</h2>', unconfigured)

    def test_deep_probe_buttons_only_on_supports_deep_services_and_forms_target_probe(self) -> None:
        payload = _sample_rich_payload()
        html_out = render_admin_monitor_page(payload)

        # Hero forms
        self.assertIn(f'action="{PROBE_ACTION_PATH}"', html_out)
        self.assertIn('name="service_key" value="all"', html_out)
        self.assertIn('name="service_key" value="ai_all"', html_out)

        # Per-service forms: extract each article card
        cards = re.findall(
            r'<article class="monitor-card[^"]*" data-service-key="([^"]+)">(.*?)</article>',
            html_out,
            flags=re.DOTALL,
        )
        card_map = dict(cards)
        self.assertEqual(len(card_map), len(payload["services"]))

        for svc in payload["services"]:
            key = svc["key"]
            card_html = card_map[key]
            # Always has light probe form
            self.assertIn(f'name="service_key" value="{key}"', card_html)
            self.assertIn('name="mode" value="light"', card_html)
            if svc["supports_deep"]:
                self.assertIn('name="mode" value="deep"', card_html)
                self.assertIn("深度验证", card_html)
            else:
                self.assertNotIn('name="mode" value="deep"', card_html)
                self.assertNotIn("深度验证", card_html)

    def test_filter_mode_abnormal_hides_ok_rows_in_ssr(self) -> None:
        payload = _sample_rich_payload()
        html_out = render_admin_monitor_page(payload, filter_mode="abnormal")
        self.assertIn('data-filter="abnormal" aria-pressed="true"', html_out)
        self.assertIn('data-filter="all" aria-pressed="false"', html_out)
        self.assertIn('class="monitor-log-row" data-abnormal="0" hidden', html_out)
        self.assertNotIn('class="monitor-log-row" data-abnormal="1" hidden', html_out)

    def test_probe_forms_preserve_filter_mode_and_script_syncs_hidden_inputs(self) -> None:
        payload = _sample_rich_payload()

        # Default / all filter embeds hidden filter="all" in EVERY probe form (hero + cards)
        html_all = render_admin_monitor_page(payload, filter_mode="all")
        forms_all = re.findall(
            r'<form\b[^>]*data-probe-form="1"[^>]*>(.*?)</form>',
            html_all,
            flags=re.DOTALL,
        )
        self.assertGreaterEqual(len(forms_all), 8)
        for form_body in forms_all:
            self.assertIn('<input type="hidden" name="filter" value="all" />', form_body)
            self.assertNotIn('name="filter" value="abnormal"', form_body)

        # filter_mode="abnormal" embeds hidden filter="abnormal" in EVERY probe form (hero + cards)
        html_abn = render_admin_monitor_page(payload, filter_mode="abnormal")
        forms_abn = re.findall(
            r'<form\b[^>]*data-probe-form="1"[^>]*>(.*?)</form>',
            html_abn,
            flags=re.DOTALL,
        )
        self.assertEqual(len(forms_abn), len(forms_all))
        for form_body in forms_abn:
            self.assertIn('<input type="hidden" name="filter" value="abnormal" />', form_body)
            self.assertNotIn('name="filter" value="all"', form_body)

        # MONITOR_SCRIPT syncs all probe form hidden filter inputs on filter button click
        self.assertIn('form[data-probe-form="1"] input[name="filter"]', MONITOR_SCRIPT)
        self.assertIn("inp.value=mode", MONITOR_SCRIPT)

    def test_xss_escaping_across_all_dynamic_fields(self) -> None:
        xss = '<script>alert("xss")</script>&"quoted"'
        payload = {
            "overall_status": "down",
            "poll_interval_seconds": 60,
            "retention_days": 7,
            "scheduler_running": True,
            "services": [
                {
                    "key": "rag_llm_api",
                    "name": f"LLM {xss}",
                    "group": "external_api",
                    "description": f"desc {xss}",
                    "endpoint": f"https://evil.example/{xss}",
                    "model": f"model-{xss}",
                    "configured": True,
                    "supports_deep": True,
                    "latest": {
                        "check_id": 1,
                        "service_key": "rag_llm_api",
                        "probe_mode": "deep",
                        "status": "down",
                        "latency_ms": 999,
                        "http_status": 500,
                        "error_code": f"ERR_{xss}",
                        "summary": f"sum {xss}",
                        "detail": {
                            f"key_{xss}": f"val_{xss}",
                        },
                        "checked_at_utc": "2026-11-30T07:30:00Z",
                    },
                    "history": [
                        {
                            "status": "down",
                            "probe_mode": "deep",
                            "latency_ms": 999,
                            "error_code": f"ERR_{xss}",
                            "summary": f"hist {xss}",
                            "checked_at_utc": "2026-11-30T07:30:00Z",
                        }
                    ],
                    "stats_24h": {"active_total": 1},
                }
            ],
            "recent_checks": [
                {
                    "check_id": 1,
                    "service_key": "rag_llm_api",
                    "probe_mode": "deep",
                    "status": "down",
                    "latency_ms": 999,
                    "http_status": 500,
                    "error_code": f"ERR_{xss}",
                    "summary": f"log {xss}",
                    "checked_at_utc": "2026-11-30T07:30:00Z",
                }
            ],
            "recent_incidents": [],
        }

        html_out = render_admin_monitor_page(
            payload,
            notice=f"notice {xss}",
            notice_kind="error",
        )
        self.assertNotIn("<script>", html_out.lower())
        self.assertNotIn('alert("xss")', html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        self.assertIn('class="form-notice form-notice--error"', html_out)

    def test_no_inline_event_handlers_or_raw_script_tags_in_html(self) -> None:
        html_out = render_admin_monitor_page(_sample_rich_payload(), notice="ok")
        self.assertNotRegex(html_out, re.compile(r"<\s*script\b", re.IGNORECASE))
        self.assertNotRegex(
            html_out,
            re.compile(r"\son[a-z]+\s*=", re.IGNORECASE),
        )

    def test_monitor_script_is_csp_safe_and_handles_filter_and_forms(self) -> None:
        self.assertNotIn("eval(", MONITOR_SCRIPT)
        self.assertNotIn("new Function", MONITOR_SCRIPT)
        self.assertIn("monitor-log-filter-bar", MONITOR_SCRIPT)
        self.assertIn(".monitor-log-row", MONITOR_SCRIPT)
        self.assertIn("data-abnormal", MONITOR_SCRIPT)
        self.assertIn("data-probe-form", MONITOR_SCRIPT)
        self.assertIn("检测中…", MONITOR_SCRIPT)

    def test_extra_css_uses_css_variables_and_no_hardcoded_colors(self) -> None:
        # Must reference Reading Room custom properties
        for var_name in (
            "--surface",
            "--surface-tint",
            "--canvas",
            "--ink",
            "--body-ink",
            "--muted",
            "--rule",
            "--rule-strong",
            "--green",
            "--ochre",
            "--rust",
            "--teal",
            "--track",
            "--font-serif",
            "--font-sans",
            "--radius-small",
            "--radius-medium",
        ):
            self.assertIn(f"var({var_name})", MONITOR_EXTRA_CSS)

        # Must contain zero hardcoded hex/rgb/hsl/oklch color literals
        self.assertNotRegex(
            MONITOR_EXTRA_CSS,
            re.compile(r"#[0-9a-fA-F]{3,8}\b"),
        )
        self.assertNotRegex(
            MONITOR_EXTRA_CSS,
            re.compile(r"\b(?:rgba?|hsla?|oklch)\s*\(", re.IGNORECASE),
        )

    def test_sparkline_and_heartbeat_helpers_edge_cases(self) -> None:
        # Sparkline empty / 1 point / flat line / valid series
        svg_empty = render_latency_sparkline_svg([])
        self.assertIn("monitor-spark--empty", svg_empty)
        self.assertNotIn("<polyline", svg_empty)

        svg_one = render_latency_sparkline_svg([{"latency_ms": 120, "status": "ok"}])
        self.assertIn("monitor-spark--empty", svg_one)
        self.assertIn("<circle", svg_one)

        svg_flat = render_latency_sparkline_svg(
            [
                {"latency_ms": 100, "status": "ok"},
                {"latency_ms": 100, "status": "ok"},
                {"latency_ms": None, "status": "unconfigured"},
            ]
        )
        self.assertIn("<polyline", svg_flat)
        self.assertNotIn("NaN", svg_flat)

        # Heartbeat strip always pads up to max_bars and trims excess
        hb_empty = render_heartbeat_strip([], max_bars=12)
        self.assertEqual(hb_empty.count("monitor-hb-bar--empty"), 12)

        hb_many = render_heartbeat_strip(
            [
                {
                    "status": "ok",
                    "probe_mode": "light",
                    "latency_ms": 50 + i,
                    "summary": f"probe {i}",
                    "checked_at_utc": "2026-11-30T07:30:00Z",
                }
                for i in range(50)
            ],
            max_bars=36,
        )
        self.assertEqual(hb_many.count("monitor-hb-bar--ok"), 36)
        self.assertEqual(hb_many.count("monitor-hb-bar--empty"), 0)
        self.assertIn("11-30 15:30:00", hb_many)
        self.assertIn("轻量", hb_many)
        self.assertIn("正常", hb_many)

    def test_unconfigured_service_ignores_stale_ok_latest_and_excluded_from_group_ok_count(self) -> None:
        payload = {
            "overall_status": "ok",
            "poll_interval_seconds": 300,
            "retention_days": 14,
            "scheduler_running": True,
            "services": [
                {
                    "key": "decision_api",
                    "name": "决策路由 API",
                    "group": "external_api",
                    "description": "决策路由",
                    "endpoint": "",
                    "model": "",
                    "configured": False,
                    "supports_deep": True,
                    # Stale historical ok check in SQLite after slot was cleared
                    "latest": {
                        "status": "ok",
                        "probe_mode": "light",
                        "latency_ms": 145,
                        "summary": "旧历史记录",
                        "checked_at_utc": "2026-11-30T07:30:00Z",
                    },
                    "history": [],
                    "stats_24h": {"active_total": 50},
                },
                {
                    "key": "rag_llm_api",
                    "name": "RAG LLM API",
                    "group": "external_api",
                    "description": "RAG LLM",
                    "endpoint": "https://llm.example.com/v1",
                    "model": "qwen-plus",
                    "configured": True,
                    "supports_deep": True,
                    "latest": {
                        "status": "ok",
                        "probe_mode": "light",
                        "latency_ms": 200,
                        "summary": "正常",
                        "checked_at_utc": "2026-11-30T07:30:00Z",
                    },
                    "history": [],
                    "stats_24h": {},
                },
            ],
            "recent_checks": [],
            "recent_incidents": [],
        }
        html_out = render_admin_monitor_page(payload)
        self.assertIn("暂无 24h 有效探活样本", html_out)
        # decision_api card must show unconfigured (not ok / not 145 ms)
        cards = dict(
            re.findall(
                r'<article class="(monitor-card[^"]*)" data-service-key="([^"]+)">(.*?)</article>',
                html_out,
                flags=re.DOTALL,
            )
            and [
                (k, (cls, body))
                for cls, k, body in re.findall(
                    r'<article class="(monitor-card[^"]*)" data-service-key="([^"]+)">(.*?)</article>',
                    html_out,
                    flags=re.DOTALL,
                )
            ]
        )
        self.assertIn("monitor-card--unconfigured", cards["decision_api"][0])
        self.assertNotIn("145 ms", cards["decision_api"][1])
        self.assertIn("monitor-card--ok", cards["rag_llm_api"][0])
        # Group header counts only configured ok services (1 / 2, not 2 / 2)
        self.assertIn('<span class="period-chip">1 / 2 正常</span>', html_out)

if __name__ == "__main__":
    unittest.main()
