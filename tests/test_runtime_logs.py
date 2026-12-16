"""Unit tests for SQLite system_logs persistence, redaction, RuntimeLogHub, and stdlib bridge."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from support_backend.db import SupportStore
from support_backend.runtime_logs import (
    RuntimeLogHandler,
    RuntimeLogHub,
    format_exception_detail,
    mask_reader_id,
    override_log_store,
    sanitize_log_detail,
    sanitize_log_text,
)
from support_backend.schema import SCHEMA_VERSION


class SystemLogsStoreTest(unittest.TestCase):
    def test_schema_v7_and_v6_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy.db"
            # Seed a minimal schema_meta at version 6
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '6')")
            conn.commit()
            conn.close()

            store = SupportStore(db_path)
            try:
                self.assertGreaterEqual(SCHEMA_VERSION, 7)
                self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)
                entry = store.record_system_log(
                    level="info",
                    component="relay",
                    event="wechat.inbound",
                    flow_stage="微信云托管 → 入站接收",
                    summary="收到文本消息",
                    seq=1,
                )
                self.assertGreater(entry.log_id, 0)
                self.assertEqual(entry.level, "info")
                self.assertEqual(entry.flow_stage, "微信云托管 → 入站接收")
            finally:
                store.close()

    def test_query_filters_counts_like_escaping_and_pagination(self) -> None:
        now = 1_764_600_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db", clock=lambda: now)
            try:
                l1 = store.record_system_log(
                    level="debug",
                    component="tier2",
                    event="tier2.retrieved",
                    summary="检索命中 100% 匹配 chunk_1",
                    detail={"top_score": 0.91, "chunks": [{"title": "常见问题"}]},
                    seq=10,
                    batch_id=3,
                    duration_ms=85,
                    created_at_epoch=now - 3600,
                )
                l2 = store.record_system_log(
                    level="info",
                    component="responder",
                    event="triage.plan_ready",
                    flow_stage="Tier 1b 决策 → Tier 2 RAG",
                    summary="进入公开文档检索",
                    seq=10,
                    batch_id=3,
                    case_id=2,
                    duration_ms=420,
                    created_at_epoch=now - 1800,
                )
                l3 = store.record_system_log(
                    level="warning",
                    component="llm",
                    event="llm.candidate_failed",
                    flow_stage="模型路由 → 候选失败重试",
                    summary="主模型超时，切换备选",
                    batch_id=3,
                    created_at_epoch=now - 600,
                )
                l4 = store.record_system_log(
                    level="error",
                    component="outbound",
                    event="outbound.failed",
                    flow_stage="微信出站 → 发送失败",
                    summary="微信传输异常",
                    case_id=2,
                    reply_id=9,
                    created_at_epoch=now - 60,
                )
                # Older log outside 24h window
                store.record_system_log(
                    level="info",
                    component="system",
                    event="system.ready",
                    summary="服务启动完成",
                    created_at_epoch=now - 48 * 3600,
                )

                all_res = store.query_system_logs(limit=2, offset=0, now_epoch=now)
                self.assertEqual(all_res["total"], 5)
                self.assertEqual(len(all_res["items"]), 2)
                self.assertTrue(all_res["has_more"])
                self.assertEqual(all_res["counts_by_level"], {"debug": 1, "info": 2, "warning": 1, "error": 1, "all": 5})
                self.assertEqual(all_res["counts_24h"], {"debug": 1, "info": 1, "warning": 1, "error": 1, "all": 4})

                # Trace by batch_id in ascending order
                trace_res = store.query_system_logs(batch_id=3, order="asc", now_epoch=now)
                self.assertEqual([x.log_id for x in trace_res["items"]], [l1.log_id, l2.log_id, l3.log_id])
                self.assertEqual(trace_res["counts_by_level"]["debug"], 1)
                self.assertEqual(trace_res["counts_by_level"]["info"], 1)
                self.assertEqual(trace_res["counts_by_level"]["warning"], 1)
                self.assertEqual(trace_res["counts_by_level"]["error"], 0)

                # Filter by level + component
                err_res = store.query_system_logs(level="error", component="outbound", now_epoch=now)
                self.assertEqual(err_res["total"], 1)
                self.assertEqual(err_res["items"][0].log_id, l4.log_id)
                self.assertEqual(err_res["items"][0].reply_id, 9)

                # Keyword LIKE escaping for literal `%` and `_`
                pct_res = store.query_system_logs(q="100%", now_epoch=now)
                self.assertEqual(pct_res["total"], 1)
                self.assertEqual(pct_res["items"][0].log_id, l1.log_id)

                under_res = store.query_system_logs(q="chunk_1", now_epoch=now)
                self.assertEqual(under_res["total"], 1)
                self.assertEqual(under_res["items"][0].log_id, l1.log_id)

                # Incremental polling via after_id
                feed_res = store.query_system_logs(after_id=l2.log_id, order="asc", now_epoch=now)
                self.assertEqual([x.log_id for x in feed_res["items"]], [l3.log_id, l4.log_id, 5])
            finally:
                store.close()

    def test_purge_and_clear_retention(self) -> None:
        now = 1_764_600_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db", clock=lambda: now)
            try:
                # Expired debug (4 days old > 3d debug TTL)
                store.record_system_log(
                    level="debug", component="tier2", event="d.old", summary="old debug",
                    created_at_epoch=now - 4 * 86400,
                )
                # Fresh debug (1 day old)
                store.record_system_log(
                    level="debug", component="tier2", event="d.fresh", summary="fresh debug",
                    created_at_epoch=now - 1 * 86400,
                )
                # Info 4 days old (still within 7d normal TTL)
                store.record_system_log(
                    level="info", component="relay", event="i.mid", summary="mid info",
                    created_at_epoch=now - 4 * 86400,
                )
                # Expired info (10 days old > 7d TTL)
                store.record_system_log(
                    level="info", component="relay", event="i.old", summary="old info",
                    created_at_epoch=now - 10 * 86400,
                )

                deleted = store.purge_expired_system_logs(now_epoch=now)
                self.assertEqual(deleted, 2)
                remaining = store.query_system_logs(now_epoch=now)
                self.assertEqual(remaining["total"], 2)
                self.assertEqual({x.event for x in remaining["items"]}, {"d.fresh", "i.mid"})

                # Clear only debug logs
                cleared_debug = store.clear_system_logs(level="debug")
                self.assertEqual(cleared_debug, 1)
                after_clear = store.query_system_logs(now_epoch=now)
                self.assertEqual(after_clear["total"], 1)
                self.assertEqual(after_clear["items"][0].event, "i.mid")

                # Clear all
                self.assertEqual(store.clear_system_logs(), 1)
                self.assertEqual(store.query_system_logs(now_epoch=now)["total"], 0)
            finally:
                store.close()

    def test_system_logs_non_finite_float_write_and_legacy_read(self) -> None:
        import json

        now = 1_764_600_000.0
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "nan_logs.db", clock=lambda: now)
            try:
                snap = store.record_system_log(
                    level="warning",
                    component="tier2",
                    event="tier2.nan_metric",
                    summary="non-finite metrics",
                    detail={
                        "score": float("nan"),
                        "inf": float("inf"),
                        "nested": {"ninf": float("-inf"), "arr": [float("nan"), 1.25]},
                    },
                    duration_ms=float("nan"),  # type: ignore[arg-type]
                    created_at_epoch=now,
                )
                self.assertIsNone(snap.duration_ms)
                self.assertIsNone(snap.detail["score"])
                self.assertIsNone(snap.detail["inf"])
                self.assertIsNone(snap.detail["nested"]["ninf"])
                self.assertEqual(snap.detail["nested"]["arr"], [None, 1.25])

                raw_row = store._conn.execute(
                    "SELECT detail_json FROM system_logs WHERE log_id = ?",
                    (snap.log_id,),
                ).fetchone()
                self.assertNotIn("NaN", raw_row["detail_json"])
                self.assertNotIn("Infinity", raw_row["detail_json"])

                # Simulate legacy row containing raw NaN / Infinity tokens in SQLite
                with store._conn:
                    cur = store._conn.execute(
                        """
                        INSERT INTO system_logs (
                            level, component, event, flow_stage, summary, detail_json,
                            created_at_epoch, created_at_utc
                        ) VALUES ('info', 'tier2', 'tier2.legacy_nan', '', 'legacy row',
                                  '{"score": NaN, "hi": Infinity, "lo": -Infinity, "ok": 42}',
                                  ?, '2025-12-01T00:00:00+00:00')
                        """,
                        (now + 1.0,),
                    )
                    legacy_id = int(cur.lastrowid)

                queried = store.query_system_logs(order="asc", now_epoch=now + 2.0)
                by_id = {item.log_id: item for item in queried["items"]}
                self.assertEqual(
                    by_id[legacy_id].detail,
                    {"score": None, "hi": None, "lo": None, "ok": 42},
                )
                # Strict RFC 8259 JSON serialization succeeds for both rows
                for item in queried["items"]:
                    json.dumps(item.detail, allow_nan=False)
            finally:
                store.close()


class RuntimeLogHubAndRedactionTest(unittest.TestCase):
    def test_sanitization_redacts_secrets_queries_and_openids(self) -> None:
        raw_text = (
            "Failed auth Bearer eyJhbGciOiJIUzI1NiJ9.abc "
            "key=sk-1234567890abcdef "
            "url=https://api.weixin.qq.com/cgi-bin/message/custom/send?access_token=SECRET123&foo=bar "
            "password=hunter2"
        )
        cleaned = sanitize_log_text(raw_text)
        self.assertNotIn("eyJhbGci", cleaned)
        self.assertNotIn("sk-1234567890abcdef", cleaned)
        self.assertNotIn("SECRET123", cleaned)
        self.assertNotIn("hunter2", cleaned)
        self.assertIn("https://api.weixin.qq.com/cgi-bin/message/custom/send", cleaned)
        self.assertIn("[REDACTED]", cleaned)

        detail = sanitize_log_detail(
            {
                "api_key": "sk-super-secret",
                "reader_id": "oRealOpenId12345",
                "from_user": "oRealOpenId12345",
                "token_count": 128,
                "nested": {"cookie": "sid=abc", "endpoint": "https://llm.example/v1/chat?key=xyz"},
            }
        )
        self.assertEqual(detail["api_key"], "[REDACTED]")
        self.assertEqual(detail["reader_id"], mask_reader_id("oRealOpenId12345"))
        self.assertTrue(detail["reader_id"].startswith("r#"))
        self.assertEqual(detail["reader_id"], detail["from_user"])
        self.assertNotIn("oRealOpenId12345", str(detail))
        self.assertEqual(detail["token_count"], 128)
        self.assertEqual(detail["nested"]["cookie"], "[REDACTED]")
        self.assertEqual(detail["nested"]["endpoint"], "https://llm.example/v1/chat")

    def test_sanitization_redacts_basic_auth_and_json_quoted_secrets(self) -> None:
        basic_header = sanitize_log_text("Authorization: Basic dXNlcjpwYXNz")
        self.assertNotIn("dXNlcjpwYXNz", basic_header)
        self.assertEqual(basic_header, "Authorization: Basic [REDACTED]")

        basic_inline = sanitize_log_text("Failed auth Basic dXNlcjpwYXNz from upstream")
        self.assertNotIn("dXNlcjpwYXNz", basic_inline)
        self.assertEqual(basic_inline, "Failed auth Basic [REDACTED] from upstream")

        bearer_header = sanitize_log_text("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc")
        self.assertNotIn("eyJhbGci", bearer_header)
        self.assertEqual(bearer_header, "Authorization: Bearer [REDACTED]")

        json_secrets = sanitize_log_text(
            '{"api_key":"secret_key_1", "access_token": "wx_secret_123", '
            '"Authorization": "Basic dXNlcjpwYXNz", "token_count": 128}'
        )
        self.assertNotIn("secret_key_1", json_secrets)
        self.assertNotIn("wx_secret_123", json_secrets)
        self.assertNotIn("dXNlcjpwYXNz", json_secrets)
        self.assertIn('"api_key":"[REDACTED]"', json_secrets)
        self.assertIn('"access_token": "[REDACTED]"', json_secrets)
        self.assertIn('"Authorization": "Basic [REDACTED]"', json_secrets)
        self.assertIn('"token_count": 128', json_secrets)

        quoted_kv = sanitize_log_text(
            'password="hunter2" token=\'my_tok\' secret="top secret value" api_key=raw_key_9'
        )
        self.assertNotIn("hunter2", quoted_kv)
        self.assertNotIn("my_tok", quoted_kv)
        self.assertNotIn("top secret value", quoted_kv)
        self.assertNotIn("raw_key_9", quoted_kv)
        self.assertIn('password="[REDACTED]"', quoted_kv)
        self.assertIn("token='[REDACTED]'", quoted_kv)
        self.assertIn('secret="[REDACTED]"', quoted_kv)
        self.assertIn("api_key=[REDACTED]", quoted_kv)

    def test_non_finite_floats_sanitized_in_detail_and_hub_emit(self) -> None:
        import json

        cleaned = sanitize_log_detail(
            {
                "nan_val": float("nan"),
                "inf_val": float("inf"),
                "ninf_val": float("-inf"),
                "finite_val": 0.123456,
                "nested": {"vals": [float("nan"), float("inf"), 3.14159]},
            }
        )
        self.assertIsNone(cleaned["nan_val"])
        self.assertIsNone(cleaned["inf_val"])
        self.assertIsNone(cleaned["ninf_val"])
        self.assertEqual(cleaned["finite_val"], 0.1235)
        self.assertEqual(cleaned["nested"]["vals"], [None, None, 3.1416])

        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "emit_nan.db")
            hub = RuntimeLogHub()
            hub.attach_store(store)
            try:
                snap_nan = hub.emit(
                    "warning",
                    "tier2",
                    "tier2.nan_duration",
                    "nan duration should not crash",
                    detail={"score": float("nan"), "ratio": float("inf")},
                    duration_ms=float("nan"),  # type: ignore[arg-type]
                    also_stdlib=False,
                )
                snap_inf = hub.emit(
                    "warning",
                    "tier2",
                    "tier2.inf_duration",
                    "inf duration should not crash",
                    duration_ms=float("inf"),  # type: ignore[arg-type]
                    also_stdlib=False,
                )
                self.assertIsNotNone(snap_nan)
                self.assertIsNotNone(snap_inf)
                assert snap_nan is not None and snap_inf is not None
                self.assertIsNone(snap_nan.duration_ms)
                self.assertIsNone(snap_inf.duration_ms)
                self.assertIsNone(snap_nan.detail["score"])
                self.assertIsNone(snap_nan.detail["ratio"])
                json.dumps(snap_nan.detail, allow_nan=False)
            finally:
                hub.detach_store(store)
                store.close()

    def test_attach_none_keeps_bounded_buffer_until_store_is_available(self) -> None:
        hub = RuntimeLogHub(max_buffer=10)
        for i in range(12):
            hub.emit("info", "system", "test.buffered", str(i), also_stdlib=False)

        hub.attach_store(None, flush_buffer=True)
        self.assertEqual([log.summary for log in hub.buffered_logs()], [str(i) for i in range(11, 1, -1)])

        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "logs.db")
            try:
                hub.attach_store(store, flush_buffer=True)
                self.assertEqual(
                    [log.summary for log in store.query_system_logs(order="asc")["items"]],
                    [str(i) for i in range(2, 12)],
                )
                self.assertEqual(hub.buffered_logs(), [])
            finally:
                store.close()

    def test_flush_retries_only_unwritten_entries_in_order(self) -> None:
        for fail_at, raises in (("first", True), ("second", True), ("second", False)):
            with self.subTest(fail_at=fail_at, raises=raises), tempfile.TemporaryDirectory() as tmpdir:
                hub = RuntimeLogHub()
                entries = ["first", "second", "third"]
                for entry in entries:
                    hub.emit("info", "system", "test.buffered", entry, also_stdlib=False)
                store = SupportStore(Path(tmpdir) / "logs.db")
                try:
                    record = store.record_system_log

                    def fail_record(**kwargs):
                        if kwargs["summary"] == fail_at:
                            if raises:
                                raise sqlite3.OperationalError("injected write failure")
                            return None
                        return record(**kwargs)

                    with patch.object(store, "record_system_log", side_effect=fail_record):
                        hub.attach_store(store, flush_buffer=True)
                    failed_index = entries.index(fail_at)
                    self.assertEqual(
                        [log.summary for log in store.query_system_logs(order="asc")["items"]],
                        entries[:failed_index],
                    )
                    self.assertEqual([log.summary for log in hub.buffered_logs()], entries[failed_index:][::-1])

                    hub.attach_store(store, flush_buffer=True)
                    self.assertEqual([log.summary for log in store.query_system_logs(order="asc")["items"]], entries)
                    self.assertEqual(hub.buffered_logs(), [])
                finally:
                    store.close()

    def test_concurrent_emit_during_failed_flush_preserves_bounded_fifo(self) -> None:
        hub = RuntimeLogHub(max_buffer=10)
        for i in range(10):
            hub.emit("info", "system", "test.buffered", str(i), also_stdlib=False)

        flushing = Event()
        overlap = Barrier(2, timeout=5)

        def fail_record(**kwargs):
            if kwargs["summary"] == "0":
                flushing.set()
                overlap.wait()
            raise sqlite3.OperationalError("injected write failure")

        def emit_new_log() -> None:
            overlap.wait()
            hub.emit("info", "system", "test.buffered", "10", also_stdlib=False)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "logs.db")
            try:
                with patch.object(store, "record_system_log", side_effect=fail_record), ThreadPoolExecutor(2) as pool:
                    flush = pool.submit(hub.attach_store, store, flush_buffer=True)
                    self.assertTrue(flushing.wait(timeout=5))
                    emitted = pool.submit(emit_new_log)
                    flush.result(timeout=5)
                    emitted.result(timeout=5)
                hub.attach_store(store, flush_buffer=True)
                self.assertEqual(
                    [log.summary for log in store.query_system_logs(order="asc")["items"]],
                    [str(i) for i in range(1, 11)],
                )
                self.assertEqual(hub.buffered_logs(), [])
            finally:
                store.close()

    def test_concurrent_flush_retries_only_unwritten_entries_on_second_store(self) -> None:
        hub = RuntimeLogHub()
        for entry in ("first", "second", "third"):
            hub.emit("info", "system", "test.buffered", entry, also_stdlib=False)

        flushing = Event()
        overlap = Barrier(2, timeout=5)
        with tempfile.TemporaryDirectory() as tmpdir:
            first_store = SupportStore(Path(tmpdir) / "first.db")
            second_store = SupportStore(Path(tmpdir) / "second.db")
            record = first_store.record_system_log

            def fail_second_write(**kwargs):
                if kwargs["summary"] == "second":
                    flushing.set()
                    overlap.wait()
                    raise sqlite3.OperationalError("injected write failure")
                return record(**kwargs)

            def retry_on_second_store() -> None:
                overlap.wait()
                hub.attach_store(second_store, flush_buffer=True)

            try:
                with patch.object(first_store, "record_system_log", side_effect=fail_second_write), ThreadPoolExecutor(2) as pool:
                    flush = pool.submit(hub.attach_store, first_store, flush_buffer=True)
                    self.assertTrue(flushing.wait(timeout=5))
                    retry = pool.submit(retry_on_second_store)
                    flush.result(timeout=5)
                    retry.result(timeout=5)

                self.assertEqual([log.summary for log in first_store.query_system_logs(order="asc")["items"]], ["first"])
                self.assertEqual(
                    [log.summary for log in second_store.query_system_logs(order="asc")["items"]],
                    ["second", "third"],
                )
                self.assertEqual(hub.buffered_logs(), [])
            finally:
                first_store.close()
                second_store.close()

    def test_hub_and_stdlib_bridge_without_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            hub = RuntimeLogHub()
            hub.attach_store(store)
            logger = logging.getLogger("test.runtime_logs.bridge")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            handler = RuntimeLogHandler(hub)
            logger.addHandler(handler)
            try:
                # 1. Direct structured emit with also_stdlib=False
                snap = hub.emit(
                    "info",
                    "filter",
                    "filter.classified",
                    "消息分类为提问并进入队列",
                    flow_stage="Filter → 进入提问队列",
                    detail={"category": "question", "reader_id": "oSecretOpenId"},
                    seq=42,
                    batch_id=7,
                    also_stdlib=False,
                )
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap.trace_id, "batch:7")
                self.assertTrue(snap.detail["reader_id"].startswith("r#"))

                # 2. Legacy stdlib logging captured once with extracted IDs
                logger.warning("Support batch triage failed: batch_id=7 seq=42 duration_ms=315 reason=TimeoutError")
                try:
                    raise RuntimeError("upstream boom token=abc123456")
                except RuntimeError:
                    logger.exception("Unhandled error in worker")

                # 3. Record flagged `_runtime_log_recorded` is skipped by handler (no duplicate)
                logger.info("Already recorded", extra={"_runtime_log_recorded": True})

                res = store.query_system_logs(order="asc")
                self.assertEqual(res["total"], 3)
                self.assertEqual(res["items"][0].event, "filter.classified")
                self.assertEqual(res["items"][1].level, "warning")
                self.assertEqual(res["items"][1].batch_id, 7)
                self.assertEqual(res["items"][1].seq, 42)
                self.assertEqual(res["items"][1].duration_ms, 315)
                self.assertEqual(res["items"][2].level, "error")
                self.assertIn("exception", res["items"][2].detail)
                self.assertNotIn("abc123456", str(res["items"][2].detail))

                # 4. Closing store gracefully falls back to ring buffer instead of raising
                store.close()
                fallback = hub.emit("debug", "system", "after.close", "closed db fallback", also_stdlib=False)
                self.assertIsNotNone(fallback)
                assert fallback is not None
                self.assertLess(fallback.log_id, 0)
                self.assertEqual(len(hub.buffered_logs()), 1)
            finally:
                logger.removeHandler(handler)
                hub.detach_store(store)

    def test_format_exception_detail(self) -> None:
        try:
            raise ValueError("bad api_key=sk-1234567890")
        except ValueError as exc:
            detail = format_exception_detail(exc)
        self.assertEqual(detail["error_type"], "ValueError")
        self.assertNotIn("sk-1234567890", detail["error_msg"])
        self.assertIn("test_runtime_logs.py", detail.get("loc", ""))

    def test_store_export_system_logs_filters_order_and_truncation(self) -> None:
        now = 1_796_200_000.0
        with tempfile.TemporaryDirectory() as tmp:
            store = SupportStore(Path(tmp) / "export.db", clock=lambda: now)
            try:
                for idx in range(5):
                    store.record_system_log(
                        level="error" if idx % 2 == 0 else "info",
                        component="tier2" if idx < 3 else "outbound",
                        event=f"evt.{idx}",
                        flow_stage="流转测试",
                        summary=f"第 {idx} 条日志",
                        batch_id=10 if idx < 4 else 20,
                        created_at_epoch=now - (5 - idx) * 60.0,
                    )

                # All 5 rows, asc order, truncated when limit=3
                items, truncated = store.export_system_logs(order="asc", limit=3)
                self.assertTrue(truncated)
                self.assertEqual([it.event for it in items], ["evt.0", "evt.1", "evt.2"])

                # Exact fit: not truncated
                all_items, all_truncated = store.export_system_logs(order="desc", limit=5)
                self.assertFalse(all_truncated)
                self.assertEqual([it.event for it in all_items], ["evt.4", "evt.3", "evt.2", "evt.1", "evt.0"])

                # Combined filter parity (level + component + batch_id + search)
                filtered, filt_trunc = store.export_system_logs(
                    level="error",
                    component="tier2",
                    batch_id=10,
                    q="第 2 条",
                )
                self.assertFalse(filt_trunc)
                self.assertEqual(len(filtered), 1)
                self.assertEqual(filtered[0].event, "evt.2")
            finally:
                store.close()

    def test_override_log_store_isolates_attached_store_and_buffer_across_asyncio_to_thread(self) -> None:
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            prod_store = SupportStore(Path(tmp) / "prod.db")
            alt_store = SupportStore(Path(tmp) / "alt.db")
            explicit_store = SupportStore(Path(tmp) / "explicit.db")
            hub = RuntimeLogHub()
            hub.attach_store(prod_store)
            logger = logging.getLogger("test.runtime_logs.override")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            handler = RuntimeLogHandler(hub)
            logger.addHandler(handler)
            try:
                async def _emit_in_worker() -> None:
                    await asyncio.to_thread(
                        hub.emit,
                        "warning",
                        "llm",
                        "llm.candidate_failed",
                        "sandbox failure",
                        also_stdlib=False,
                    )
                    await asyncio.to_thread(logger.warning, "stdlib warning inside override")

                with override_log_store(None):
                    snap = hub.emit("error", "tier2", "tier2.invalid_json", "suppressed", also_stdlib=False)
                    self.assertIsNotNone(snap)
                    assert snap is not None
                    self.assertEqual(snap.log_id, 0)
                    asyncio.run(_emit_in_worker())
                    # Explicit store=... still writes to that explicit store (e.g. sandbox temp DB).
                    hub.emit("info", "responder", "triage.ok", "explicit target", store=explicit_store, also_stdlib=False)
                    # Nested override can redirect to a custom store and restore outer None on exit.
                    with override_log_store(alt_store):
                        hub.emit("info", "llm", "llm.redirected", "alt target", also_stdlib=False)
                    hub.emit("warning", "llm", "llm.after_nested", "still suppressed", also_stdlib=False)

                self.assertEqual(prod_store.query_system_logs()["total"], 0)
                self.assertEqual(hub.buffered_logs(), [])
                self.assertEqual(explicit_store.query_system_logs()["total"], 1)
                self.assertEqual(alt_store.query_system_logs()["total"], 1)

                # Exiting override_log_store restores normal persistence to attached prod_store.
                hub.emit("info", "llm", "llm.prod_restored", "prod resumes", also_stdlib=False)
                self.assertEqual(prod_store.query_system_logs()["total"], 1)
                self.assertEqual(prod_store.query_system_logs()["items"][0].event, "llm.prod_restored")
            finally:
                logger.removeHandler(handler)
                hub.detach_store(prod_store)
                prod_store.close()
                alt_store.close()
                explicit_store.close()


if __name__ == "__main__":
    unittest.main()
