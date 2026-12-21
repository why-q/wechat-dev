"""Comprehensive tests for Schema v10, multimodal link/image storage/routing, and pipeline media delivery."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest.mock import patch

from support_backend.db import (
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    OPERATIONAL_HISTORY_TABLES,
    SupportStore,
)
from support_backend.filters import FilterDecision, classify_message
from support_backend.media import MediaStore
from support_backend.pipeline import SupportPipeline
from support_backend.schema import SCHEMA_VERSION

# Minimal valid raster image byte payloads (magic headers + >= 12 bytes)
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_WEBP_BYTES = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00" + b"\x00" * 14


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += float(seconds)
        return self.t


def _text_payload(
    content: str,
    *,
    msg_id: str,
    reader: str = "openid_reader_1",
    account: str = "gh_lib",
) -> dict[str, Any]:
    return {
        "transport": "cloud",
        "to_user": account,
        "from_user": reader,
        "msg_type": "text",
        "event": "",
        "msg_id": msg_id,
        "content": content,
        "raw_body": "",
    }


def _link_payload(
    *,
    msg_id: str,
    title: str = "汕大图书馆数据库访问指南",
    description: str = "校外访问知网与Web of Science操作说明",
    url: str = "https://lib.stu.edu.cn/guide/vpn",
    reader: str = "openid_reader_1",
    account: str = "gh_lib",
    content: str = "",
) -> dict[str, Any]:
    raw_xml = (
        "<xml>"
        f"<ToUserName><![CDATA[{account}]]></ToUserName>"
        f"<FromUserName><![CDATA[{reader}]]></FromUserName>"
        "<MsgType><![CDATA[link]]></MsgType>"
        f"<Title><![CDATA[{title}]]></Title>"
        f"<Description><![CDATA[{description}]]></Description>"
        f"<Url><![CDATA[{url}]]></Url>"
        f"<MsgId>{msg_id}</MsgId>"
        "</xml>"
    )
    return {
        "transport": "cloud",
        "to_user": account,
        "from_user": reader,
        "msg_type": "link",
        "event": "",
        "msg_id": msg_id,
        "content": content,
        "raw_body": raw_xml,
    }


def _image_payload(
    *,
    msg_id: str,
    media_id: str = "wx_media_12345",
    pic_url: str = "https://mmbiz.qpic.cn/mmbiz_png/example123/0",
    reader: str = "openid_reader_1",
    account: str = "gh_lib",
) -> dict[str, Any]:
    raw_xml = (
        "<xml>"
        f"<ToUserName><![CDATA[{account}]]></ToUserName>"
        f"<FromUserName><![CDATA[{reader}]]></FromUserName>"
        "<MsgType><![CDATA[image]]></MsgType>"
        f"<MediaId><![CDATA[{media_id}]]></MediaId>"
        f"<PicUrl><![CDATA[{pic_url}]]></PicUrl>"
        f"<MsgId>{msg_id}</MsgId>"
        "</xml>"
    )
    return {
        "transport": "cloud",
        "to_user": account,
        "from_user": reader,
        "msg_type": "image",
        "event": "",
        "msg_id": msg_id,
        "content": "",
        "raw_body": raw_xml,
    }


def _create_v9_sqlite(db_path: Path) -> None:
    """Create a realistic Schema v9 SQLite DB (without media_attachments or v10 columns)."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '9');
            INSERT INTO schema_meta(key, value) VALUES('daily_inbound_stats_backfilled', '1');

            CREATE TABLE feedback_records (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL, event_seq INTEGER,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'recorded',
                staff_note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE staff_cases (
                case_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                source_batch_id INTEGER, source_event_seq INTEGER,
                case_kind TEXT NOT NULL DEFAULT 'staff_todo',
                status TEXT NOT NULL DEFAULT 'open',
                summary TEXT NOT NULL, latest_message TEXT NOT NULL,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL,
                closed_at_utc TEXT, resolution_note TEXT NOT NULL DEFAULT '',
                closed_by TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE merge_batches (
                batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL, status TEXT NOT NULL,
                first_received_at_epoch REAL NOT NULL, last_received_at_epoch REAL NOT NULL,
                quiet_deadline_epoch REAL NOT NULL, max_deadline_epoch REAL NOT NULL,
                flush_at_epoch REAL NOT NULL, message_count INTEGER NOT NULL DEFAULT 0,
                merged_text TEXT, flushed_at_epoch REAL,
                route_stage TEXT NOT NULL DEFAULT 'pending',
                staff_case_id INTEGER REFERENCES staff_cases(case_id),
                generation INTEGER NOT NULL DEFAULT 1,
                preempt_count INTEGER NOT NULL DEFAULT 0,
                preempt_locked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE inbound_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT UNIQUE, transport TEXT NOT NULL,
                received_at_epoch REAL NOT NULL, received_at_utc TEXT NOT NULL,
                create_time TEXT NOT NULL, account_id TEXT NOT NULL,
                reader_id TEXT NOT NULL, msg_type TEXT NOT NULL, event TEXT NOT NULL,
                msg_id TEXT, content TEXT NOT NULL, filter_category TEXT NOT NULL,
                filter_reason TEXT NOT NULL,
                batch_id INTEGER REFERENCES merge_batches(batch_id),
                staff_case_id INTEGER REFERENCES staff_cases(case_id),
                feedback_id INTEGER REFERENCES feedback_records(feedback_id),
                client_ip TEXT NOT NULL, wx_headers_json TEXT NOT NULL,
                raw_body TEXT NOT NULL, expires_at_epoch REAL
            );
            CREATE TABLE daily_inbound_stats (day_utc8 TEXT PRIMARY KEY, total_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE batch_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL REFERENCES merge_batches(batch_id),
                event_seq INTEGER NOT NULL UNIQUE REFERENCES inbound_events(seq),
                received_at_epoch REAL NOT NULL, text_content TEXT NOT NULL
            );
            CREATE TABLE staff_case_messages (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER NOT NULL REFERENCES staff_cases(case_id),
                batch_id INTEGER REFERENCES merge_batches(batch_id),
                event_seq INTEGER REFERENCES inbound_events(seq),
                sender_role TEXT NOT NULL, content TEXT NOT NULL,
                operator_username TEXT NOT NULL DEFAULT '',
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL
            );
            CREATE TABLE outbound_replies (
                reply_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                trigger_kind TEXT NOT NULL, trigger_ref_id INTEGER,
                content TEXT NOT NULL, delivery_mode TEXT NOT NULL,
                status TEXT NOT NULL, errcode INTEGER,
                errmsg TEXT NOT NULL DEFAULT '', duration_ms INTEGER,
                operator_username TEXT NOT NULL DEFAULT '',
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL
            );
            CREATE TABLE clarification_states (
                clarify_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL, status TEXT NOT NULL,
                original_batch_id INTEGER REFERENCES merge_batches(batch_id),
                original_question TEXT NOT NULL, clarify_prompt TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                asked_at_epoch REAL NOT NULL, asked_at_utc TEXT NOT NULL,
                expires_at_epoch REAL NOT NULL, consumed_at_utc TEXT
            );
            CREATE TABLE triage_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL REFERENCES merge_batches(batch_id),
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                generation INTEGER NOT NULL DEFAULT 1,
                clarified_already INTEGER NOT NULL DEFAULT 0,
                stage_path TEXT NOT NULL, decision_route TEXT NOT NULL DEFAULT '',
                decision_preset_id TEXT NOT NULL DEFAULT '',
                decision_confidence REAL, decision_duration_ms INTEGER,
                preset_id TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
                section_title TEXT NOT NULL DEFAULT '', reply_preview TEXT NOT NULL DEFAULT '',
                staff_case_id INTEGER REFERENCES staff_cases(case_id),
                learned_rule_id INTEGER,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL
            );
            CREATE TABLE triage_feedback (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL UNIQUE REFERENCES triage_runs(run_id) ON DELETE CASCADE,
                expected_route TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                operator_username TEXT NOT NULL DEFAULT '',
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL
            );

            INSERT INTO staff_cases(
                case_id, account_id, reader_id, case_kind, status,
                summary, latest_message, created_at_epoch, created_at_utc,
                updated_at_epoch, updated_at_utc
            ) VALUES (1, 'gh_lib', 'o_legacy', 'staff_todo', 'open',
                      'v9旧工单', 'v9旧消息', 1750000000.0, '2025-06-15T00:00:00+00:00',
                      1750000000.0, '2025-06-15T00:00:00+00:00');

            INSERT INTO inbound_events(
                seq, dedup_key, transport, received_at_epoch, received_at_utc, create_time,
                account_id, reader_id, msg_type, event, msg_id, content,
                filter_category, filter_reason, staff_case_id,
                client_ip, wx_headers_json, raw_body, expires_at_epoch
            ) VALUES (1, 'msg:gh_lib:legacy1', 'cloud', 1750000000.0, '2025-06-15T00:00:00+00:00', '',
                      'gh_lib', 'o_legacy', 'text', '', 'legacy1', 'v9旧消息',
                      'question', 'normal_text_question', 1,
                      '127.0.0.1', '{}', '', 1750604800.0);

            INSERT INTO staff_case_messages(
                item_id, case_id, event_seq, sender_role, content, operator_username,
                created_at_epoch, created_at_utc
            ) VALUES (1, 1, 1, 'reader', 'v9旧消息', '', 1750000000.0, '2025-06-15T00:00:00+00:00');

            INSERT INTO outbound_replies(
                reply_id, account_id, reader_id, trigger_kind, trigger_ref_id,
                content, delivery_mode, status, operator_username,
                created_at_epoch, created_at_utc
            ) VALUES (1, 'gh_lib', 'o_legacy', 'staff_case_reply', 1,
                      'v9旧回复', 'direct_https', 'sent', 'lib_old',
                      1750000010.0, '2025-06-15T00:00:10+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()


class SchemaV10AndBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_fresh_schema_v10_tables_columns_indexes_and_exports(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 10)
        self.assertEqual(DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS, 180.0)
        self.assertEqual(OPERATIONAL_HISTORY_TABLES[0], "media_attachments")

        store = SupportStore(self.root / "fresh.sqlite", clock=self.clock)
        try:
            self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)
            self.assertIsNotNone(store.media_store)
            assert store.media_store is not None
            self.assertEqual(store.media_store.root_dir, self.root / "media")

            with store._lock:
                inbound_cols = {
                    str(r["name"])
                    for r in store._conn.execute("PRAGMA table_info(inbound_events)").fetchall()
                }
                case_msg_cols = {
                    str(r["name"])
                    for r in store._conn.execute("PRAGMA table_info(staff_case_messages)").fetchall()
                }
                outbound_cols = {
                    str(r["name"])
                    for r in store._conn.execute("PRAGMA table_info(outbound_replies)").fetchall()
                }
                media_cols = {
                    str(r["name"])
                    for r in store._conn.execute("PRAGMA table_info(media_attachments)").fetchall()
                }
                indexes = {
                    str(r["name"])
                    for r in store._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }

            self.assertTrue({"link_meta_json", "context_consumed_at_epoch"}.issubset(inbound_cols))
            self.assertTrue({"attachment_id", "link_meta_json"}.issubset(case_msg_cols))
            self.assertTrue({"msg_type", "attachment_id"}.issubset(outbound_cols))
            self.assertTrue(
                {
                    "attachment_id",
                    "direction",
                    "account_id",
                    "reader_id",
                    "event_seq",
                    "batch_id",
                    "case_id",
                    "reply_id",
                    "wechat_media_id",
                    "source_url",
                    "mime_type",
                    "byte_size",
                    "storage_name",
                    "sha256",
                    "fetch_status",
                    "fetch_error",
                    "created_at_epoch",
                    "created_at_utc",
                    "expires_at_epoch",
                }.issubset(media_cols)
            )
            for idx_name in (
                "idx_media_attachments_event_seq",
                "idx_media_attachments_batch_id",
                "idx_media_attachments_case_id",
                "idx_media_attachments_reply_id",
                "idx_media_attachments_expires",
                "idx_inbound_pending_context",
            ):
                self.assertIn(idx_name, indexes)
        finally:
            store.close()

    def test_v9_inplace_migration_and_v9_backup_restore_compatibility(self) -> None:
        v9_path = self.root / "v9_source.sqlite"
        _create_v9_sqlite(v9_path)

        # 1) Restore v9 backup into a fresh v10 store
        v10_store = SupportStore(self.root / "v10_restored.sqlite", clock=self.clock)
        try:
            restored = v10_store.restore_from_sqlite(v9_path)
            self.assertEqual(restored["inbound_events"], 1)
            self.assertEqual(restored["staff_cases"], 1)
            self.assertEqual(restored["staff_case_messages"], 1)
            self.assertEqual(restored["outbound_replies"], 1)
            self.assertEqual(restored["media_attachments"], 0)

            inbox = v10_store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox), 1)
            self.assertEqual(inbox[0]["content"], "v9旧消息")
            self.assertIsNone(inbox[0]["link_meta"])
            self.assertIsNone(inbox[0]["attachment"])
            self.assertEqual(inbox[0]["staff_replies"][0]["msg_type"], "text")
            self.assertIsNone(inbox[0]["staff_replies"][0]["attachment"])
        finally:
            v10_store.close()

        # 2) Open v9 DB directly with SupportStore -> idempotent in-place migration to v10
        migrated = SupportStore(v9_path, clock=self.clock)
        try:
            self.assertEqual(migrated.overview_metrics()["schema_version"], SCHEMA_VERSION)
            case = migrated.get_staff_case_with_messages(1)
            self.assertIsNotNone(case)
            assert case is not None
            self.assertEqual(case["messages"][0]["content"], "v9旧消息")
            self.assertIsNone(case["messages"][0]["link_meta"])
            self.assertIsNone(case["messages"][0]["attachment"])
            # New image/link writes work cleanly on the migrated DB
            img_payload = _image_payload(msg_id="post-mig-img", reader="o_legacy")
            res = migrated.ingest_event(img_payload, classify_message("image", ""))
            self.assertEqual(res.staff_case_id, 1)
            self.assertIsNotNone(res.pending_media_attachment_id)
        finally:
            migrated.close()


class StickerAndLinkRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_sticker_placeholder_filtered_silently_with_clean_notification_preview(self) -> None:
        store = SupportStore(self.root / "sticker.sqlite", clock=self.clock)
        sent_texts: list[tuple[str, str]] = []
        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda r, c: (sent_texts.append((r, c)), {"ok": True})[1],
            auto_reply_enabled=True,
        )
        try:
            cursor = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]
            payload = _text_payload("[收到不支持的消息类型，暂无法显示]", msg_id="stk-1")
            res = pipeline.ingest_sync(payload)
            asyncio.run(pipeline.process_ingest_side_effects(res, payload))

            self.assertEqual(res.filter_decision.category, "invalid")
            self.assertEqual(res.filter_decision.reason, "wechat_unsupported_placeholder")
            self.assertIsNone(res.batch)
            self.assertIsNone(res.staff_case_id)
            self.assertEqual(sent_texts, [])

            notif = store.poll_inbound_message_notifications(after_seq=cursor)
            self.assertEqual(len(notif["items"]), 1)
            self.assertEqual(notif["items"][0]["message_preview"], "表情包或微信暂不支持的消息")

            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(inbox[0]["filter_reason"], "wechat_unsupported_placeholder")

            hist = store.get_inbox_message_history(res.seq)
            assert hist is not None
            self.assertEqual(hist["items"][0]["filter_reason"], "wechat_unsupported_placeholder")
        finally:
            store.close()

    def test_isolated_link_consumed_within_window_and_attached_on_case_creation(self) -> None:
        store = SupportStore(
            self.root / "link_window.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        try:
            boot_seq = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]

            # 1) Isolated link card stays silent
            lp = _link_payload(msg_id="link-1")
            r_link = store.ingest_event(lp, classify_message("link", ""))
            self.assertEqual(r_link.filter_decision.category, "unsupported")
            self.assertIsNone(r_link.batch)
            self.assertIsNone(r_link.staff_case_id)

            notif = store.poll_inbound_message_notifications(after_seq=boot_seq)
            self.assertEqual(notif["items"][0]["message_preview"], "[链接] 汕大图书馆数据库访问指南")

            # Link without title falls back to "[链接消息]"
            lp_notitle = _link_payload(
                msg_id="link-notitle",
                title="",
                description="",
                url="https://lib.stu.edu.cn/only-url",
                reader="openid_other",
            )
            store.ingest_event(lp_notitle, classify_message("link", ""))
            notif2 = store.poll_inbound_message_notifications(after_seq=notif["latest_seq"])
            self.assertEqual(notif2["items"][0]["message_preview"], "[链接消息]")

            # 2) Follow-up text within 180s consumes link and prepends title+desc+url into batch
            self.clock.advance(60.0)
            qp = _text_payload("请问这个校外访问怎么总是登录失败？", msg_id="q-after-link")
            r_q = store.ingest_event(qp, classify_message("text", qp["content"]))
            assert r_q.batch is not None
            outcome = store.flush_batch(r_q.batch.batch_id)
            assert outcome is not None
            merged = outcome.batch.merged_text or ""
            self.assertIn("[读者附带链接]", merged)
            self.assertIn("汕大图书馆数据库访问指南", merged)
            self.assertIn("校外访问知网与Web of Science操作说明", merged)
            self.assertIn("https://lib.stu.edu.cn/guide/vpn", merged)
            self.assertIn("请问这个校外访问怎么总是登录失败？", merged)

            # 3) Creating a staff case from that batch auto-attaches the link card
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="openid_reader_1",
                summary="校外访问登录失败",
                latest_message=merged,
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            detail = store.get_staff_case_with_messages(case.case_id)
            assert detail is not None
            link_msgs = [m for m in detail["messages"] if m["link_meta"] is not None]
            self.assertEqual(len(link_msgs), 1)
            self.assertEqual(link_msgs[0]["link_meta"]["url"], "https://lib.stu.edu.cn/guide/vpn")
            self.assertEqual(link_msgs[0]["link_meta"]["title"], "汕大图书馆数据库访问指南")

            # list_staff_cases also projects link_meta
            listed = store.list_staff_cases(limit=5)
            self.assertTrue(any(m["link_meta"] is not None for m in listed[0]["messages"]))

            # 4) Bare URL expired beyond 180s is NOT prepended
            store.close_staff_case(case.case_id, resolution_note="已处理", closed_by="admin")
            self.clock.advance(10.0)
            bare_p = _text_payload("https://lib.stu.edu.cn/old-link", msg_id="bare-old")
            r_bare = store.ingest_event(bare_p, classify_message("text", bare_p["content"]))
            self.assertEqual(r_bare.filter_decision.category, "unsupported")
            self.assertEqual(r_bare.filter_decision.reason, "text_only_url")

            self.clock.advance(181.0)
            late_q = _text_payload("图书馆明天几点开门？", msg_id="q-late")
            r_late = store.ingest_event(late_q, classify_message("text", late_q["content"]))
            assert r_late.batch is not None
            late_out = store.flush_batch(r_late.batch.batch_id)
            assert late_out is not None
            self.assertNotIn("old-link", late_out.batch.merged_text or "")
            self.assertEqual(late_out.batch.merged_text, "图书馆明天几点开门？")
        finally:
            store.close()

    def test_link_context_routing_active_batch_sent_clarification_and_staff_case(self) -> None:
        # 1) Active debounce batch
        store_db = SupportStore(
            self.root / "link_batch.sqlite",
            merge_enabled=True,
            replied_continuity_window_seconds=3600.0,
            clock=self.clock,
        )
        try:
            q1 = _text_payload("这个页面打不开", msg_id="lb-q1", reader="r_batch")
            res_q1 = store_db.ingest_event(q1, classify_message("text", q1["content"]))
            assert res_q1.batch is not None

            lp1 = _link_payload(msg_id="lb-l1", reader="r_batch", title="预约页面", url="https://lib.stu.edu.cn/book")
            res_l1 = store_db.ingest_event(lp1, classify_message("link", ""))
            self.assertEqual(res_l1.filter_decision.category, "question")
            self.assertEqual(res_l1.filter_decision.reason, "context_link_batch")
            assert res_l1.batch is not None
            self.assertEqual(res_l1.batch.batch_id, res_q1.batch.batch_id)
            self.assertEqual(res_l1.batch.message_count, 2)
            out1 = store_db.flush_batch(res_l1.batch.batch_id)
            assert out1 is not None
            self.assertIn("这个页面打不开", out1.batch.merged_text or "")
            self.assertIn("https://lib.stu.edu.cn/book", out1.batch.merged_text or "")

            # 2) A bare link can answer a sent clarification, not a shadow draft.
            original = _text_payload("打不开", msg_id="lc-question", reader="r_clarify")
            res_original = store_db.ingest_event(original, classify_message("text", original["content"]))
            assert res_original.batch is not None
            store_db.flush_batch(res_original.batch.batch_id)
            for status, mode, delay in (("shadow", "shadow", 0), ("sent", "direct_https", 31 * 60)):
                with self.subTest(clarification=status):
                    store_db.record_outbound_reply(
                        account_id="gh_lib", reader_id="r_clarify", trigger_kind="clarify",
                        trigger_ref_id=res_original.batch.batch_id, content="请发一下具体网址",
                        delivery_mode=mode, status=status,
                    )
                    self.clock.advance(delay)
                    bare_cl = _text_payload("https://lib.stu.edu.cn/seat", msg_id=f"lc-{status}", reader="r_clarify")
                    res_cl = store_db.ingest_event(bare_cl, classify_message("text", bare_cl["content"]))
                    if status == "shadow":
                        self.assertIsNone(res_cl.batch)
                        self.assertEqual(res_cl.filter_decision.reason, "text_only_url")
                        continue
                    self.assertEqual(res_cl.filter_decision.category, "question")
                    self.assertEqual(res_cl.filter_decision.reason, "context_link_clarify")
                    assert res_cl.batch is not None
                    out_cl = store_db.flush_batch(res_cl.batch.batch_id)
                    assert out_cl is not None
                    self.assertIn("https://lib.stu.edu.cn/seat", out_cl.batch.merged_text or "")

            # 3) Active open case -> appends directly
            open_case = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_case",
                summary="账号异常",
                latest_message="我的借书证登不上去",
            )
            lp_open = _link_payload(
                msg_id="lcase-open",
                reader="r_case",
                title="错误页链接",
                url="https://lib.stu.edu.cn/err1",
            )
            res_open = store_db.ingest_event(lp_open, classify_message("link", ""))
            self.assertEqual(res_open.staff_case_id, open_case.case_id)
            self.assertEqual(res_open.filter_decision.reason, "context_link_case")

            # 4) Replied case within continuity window -> appends and flips replied -> open
            self.assertTrue(store_db.mark_staff_case_replied(open_case.case_id, "请把页面链接发我", operator_username="lib1"))
            self.assertEqual(store_db.get_staff_case_with_messages(open_case.case_id)["status"], "replied")  # type: ignore[index]

            self.clock.advance(120.0)
            lp_replied = _link_payload(
                msg_id="lcase-replied",
                reader="r_case",
                title="补充链接",
                url="https://lib.stu.edu.cn/err2",
            )
            res_rep = store_db.ingest_event(lp_replied, classify_message("link", ""))
            self.assertEqual(res_rep.staff_case_id, open_case.case_id)
            reopened = store_db.get_staff_case_with_messages(open_case.case_id)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
            link_urls = [m["link_meta"]["url"] for m in reopened["messages"] if m["link_meta"]]
            self.assertEqual(link_urls, ["https://lib.stu.edu.cn/err1", "https://lib.stu.edu.cn/err2"])

            # 5) After the rolling session ends an isolated link stays silent.
            self.assertTrue(store_db.mark_staff_case_replied(open_case.case_id, "再次回复", operator_username="lib1"))
            self.clock.advance(86401.0)
            lp_stale = _link_payload(msg_id="lcase-stale", reader="r_case", url="https://lib.stu.edu.cn/err3")
            res_stale = store_db.ingest_event(lp_stale, classify_message("link", ""))
            self.assertIsNone(res_stale.staff_case_id)
            self.assertIsNone(res_stale.batch)
            self.assertEqual(store_db.get_staff_case_with_messages(open_case.case_id)["status"], "replied")  # type: ignore[index]
            stale_clarification = _text_payload("https://lib.stu.edu.cn/seat", msg_id="lc-stale", reader="r_clarify")
            stale = store_db.ingest_event(stale_clarification, classify_message("text", stale_clarification["content"]))
            self.assertIsNone(stale.batch)
            self.assertEqual(stale.filter_decision.reason, "text_only_url")
        finally:
            store_db.close()

        # 6) Immediate-mode active `processing` batch merges arriving link & bumps generation
        store_imm = SupportStore(
            self.root / "link_imm.sqlite",
            merge_enabled=False,
            clock=self.clock,
        )
        try:
            q_imm = _text_payload("这个系统打不开", msg_id="imm-q1", reader="r_imm")
            r_q_imm = store_imm.ingest_event(q_imm, classify_message("text", q_imm["content"]))
            assert r_q_imm.batch is not None
            self.assertEqual(r_q_imm.batch.status, "processing")
            self.assertEqual(r_q_imm.batch.generation, 1)

            l_imm = _link_payload(msg_id="imm-l1", reader="r_imm", title="故障页", url="https://lib.stu.edu.cn/imm")
            r_l_imm = store_imm.ingest_event(l_imm, classify_message("link", ""))
            self.assertEqual(r_l_imm.filter_decision.category, "question")
            self.assertEqual(r_l_imm.filter_decision.reason, "context_link_batch")
            assert r_l_imm.batch is not None
            self.assertEqual(r_l_imm.batch.batch_id, r_q_imm.batch.batch_id)
            self.assertEqual(r_l_imm.batch.generation, 2)
            self.assertIn("https://lib.stu.edu.cn/imm", r_l_imm.batch.merged_text or "")
        finally:
            store_imm.close()


class ImageSchemeAAndRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_isolated_image_silent_download_sanitized_projection_and_gif(self) -> None:
        store = SupportStore(self.root / "img_iso.sqlite", clock=self.clock)
        sent_texts: list[tuple[str, str]] = []
        fetch_calls: list[tuple[str, str]] = []

        def fake_fetch(media_id: str, pic_url: str) -> bytes:
            fetch_calls.append((media_id, pic_url))
            return _GIF_BYTES if media_id == "m_gif" else _PNG_BYTES

        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda r, c: (sent_texts.append((r, c)), {"ok": True})[1],
            fetch_media_fn=fake_fetch,
            auto_reply_enabled=True,
        )
        try:
            boot_seq = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]
            p_png = _image_payload(msg_id="img-1", media_id="m_png", pic_url="https://mmbiz.qpic.cn/a/0")
            res = pipeline.ingest_sync(p_png)
            asyncio.run(pipeline.process_ingest_side_effects(res, p_png))

            self.assertEqual(res.filter_decision.category, "unsupported")
            self.assertIsNone(res.batch)
            self.assertIsNone(res.staff_case_id)
            self.assertEqual(sent_texts, [])
            self.assertEqual(fetch_calls, [("m_png", "https://mmbiz.qpic.cn/a/0")])
            assert res.pending_media_attachment_id is not None

            att = store.get_media_attachment(res.pending_media_attachment_id)
            assert att is not None
            self.assertEqual(att["fetch_status"], "ready")
            self.assertEqual(att["mime_type"], "image/png")
            self.assertEqual(att["byte_size"], len(_PNG_BYTES))
            assert store.media_store is not None
            disk_file = store.media_store.root_dir / att["storage_name"]
            self.assertTrue(disk_file.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(disk_file).st_mode), 0o600)
            self.assertEqual(store.list_retained_media_storage_names(), [att["storage_name"]])

            # Check sanitized inbox & history projection
            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox), 1)
            pub_att = inbox[0]["attachment"]
            self.assertEqual(
                pub_att,
                {
                    "attachment_id": res.pending_media_attachment_id,
                    "url": f"/dashboard/media/{res.pending_media_attachment_id}",
                    "mime_type": "image/png",
                    "byte_size": len(_PNG_BYTES),
                    "fetch_status": "ready",
                    "is_gif": False,
                },
            )
            for forbidden in ("storage_name", "reader_id", "account_id", "wechat_media_id", "source_url"):
                self.assertNotIn(forbidden, pub_att)

            hist = store.get_inbox_message_history(res.seq)
            assert hist is not None
            self.assertEqual(hist["items"][0]["attachment"], pub_att)

            # Notification preview for image
            notif = store.poll_inbound_message_notifications(after_seq=boot_seq)
            self.assertEqual(notif["items"][0]["message_preview"], "[图片消息]")

            # GIF image sets is_gif=True
            p_gif = _image_payload(msg_id="img-gif", media_id="m_gif", reader="openid_gif")
            res_gif = pipeline.ingest_sync(p_gif)
            asyncio.run(pipeline.process_ingest_side_effects(res_gif, p_gif))
            inbox_by_seq = {row["seq"]: row for row in store.list_librarian_inbox(limit=10)}
            self.assertTrue(inbox_by_seq[res_gif.seq]["attachment"]["is_gif"])

            # Failed fetch marks status='failed' and never raises
            def failing_fetch(_mid: str, _url: str) -> bytes:
                raise RuntimeError("network_timeout")

            pipe_fail = SupportPipeline(store, fetch_media_fn=failing_fetch)
            p_bad = _image_payload(msg_id="img-bad", media_id="m_bad", reader="openid_fail")
            res_bad = pipe_fail.ingest_sync(p_bad)
            asyncio.run(pipe_fail.process_ingest_side_effects(res_bad, p_bad))
            assert res_bad.pending_media_attachment_id is not None
            bad_att = store.get_media_attachment(res_bad.pending_media_attachment_id)
            assert bad_att is not None
            self.assertEqual(bad_att["fetch_status"], "failed")
            self.assertEqual(bad_att["fetch_error"], "RuntimeError")

            # Missing fetch_media_fn marks media_fetch_unavailable
            pipe_none = SupportPipeline(store, fetch_media_fn=None)
            p_unavail = _image_payload(msg_id="img-unavail", media_id="m_unavail", reader="openid_none")
            res_unavail = pipe_none.ingest_sync(p_unavail)
            asyncio.run(pipe_none.process_ingest_side_effects(res_unavail, p_unavail))
            assert res_unavail.pending_media_attachment_id is not None
            unavail_att = store.get_media_attachment(res_unavail.pending_media_attachment_id)
            assert unavail_att is not None
            self.assertEqual(unavail_att["fetch_status"], "failed")
            self.assertEqual(unavail_att["fetch_error"], "media_fetch_unavailable")
        finally:
            store.close()

    def test_image_active_case_append_and_pre_question_auto_attach(self) -> None:
        store = SupportStore(
            self.root / "img_case.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            # A) Image arriving when active open or replied case exists appends directly & reopens replied -> open
            c1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_active",
                summary="机器报错",
                latest_message="自助借还机提示故障",
            )
            self.assertTrue(store.mark_staff_case_replied(c1.case_id, "请发一下屏幕照片", operator_username="lib1"))
            self.assertEqual(store.get_staff_case_with_messages(c1.case_id)["status"], "replied")  # type: ignore[index]

            p_img_case = _image_payload(msg_id="img-case-1", reader="r_active")
            r_ic = pipeline.ingest_sync(p_img_case)
            asyncio.run(pipeline.process_ingest_side_effects(r_ic, p_img_case))
            self.assertEqual(r_ic.staff_case_id, c1.case_id)
            assert r_ic.pending_media_attachment_id is not None

            updated_c1 = store.get_staff_case_with_messages(c1.case_id)
            assert updated_c1 is not None
            self.assertEqual(updated_c1["status"], "open")
            self.assertEqual(updated_c1["latest_message"], "[图片消息]")
            att_msgs = [m for m in updated_c1["messages"] if m["attachment"] is not None]
            self.assertEqual(len(att_msgs), 1)
            self.assertEqual(att_msgs[0]["attachment"]["attachment_id"], r_ic.pending_media_attachment_id)
            self.assertEqual(att_msgs[0]["attachment"]["mime_type"], "image/jpeg")

            # B) Image followed by text within 180s does NOT modify AI batch text,
            #    AND auto-attaches to staff case when batch creates OR appends a case!
            p_pre_img = _image_payload(msg_id="img-pre-1", reader="r_pre")
            r_pre_img = pipeline.ingest_sync(p_pre_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_pre_img, p_pre_img))
            self.assertIsNone(r_pre_img.batch)
            self.assertIsNone(r_pre_img.staff_case_id)
            assert r_pre_img.pending_media_attachment_id is not None

            self.clock.advance(30.0)
            p_q = _text_payload("这个错误码是什么意思？", msg_id="q-after-img", reader="r_pre")
            r_q = pipeline.ingest_sync(p_q)
            assert r_q.batch is not None
            outcome = store.flush_batch(r_q.batch.batch_id)
            assert outcome is not None
            # AI text MUST stay pure text (image NOT injected into prompt text)
            self.assertEqual(outcome.batch.merged_text, "这个错误码是什么意思？")

            # Escalating batch to a new staff case auto-attaches the image
            c2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_pre",
                summary="错误码求助",
                latest_message=outcome.batch.merged_text or "",
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            c2_detail = store.get_staff_case_with_messages(c2.case_id)
            assert c2_detail is not None
            c2_att_ids = [
                m["attachment"]["attachment_id"]
                for m in c2_detail["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(c2_att_ids, [r_pre_img.pending_media_attachment_id])

            # Same auto-attach when appending a follow-up batch with a pre-bound image
            store.close_staff_case(c2.case_id, resolution_note="暂结", closed_by="lib1")
            self.clock.advance(20.0)
            p_pre_img2 = _image_payload(msg_id="img-pre-2", reader="r_pre")
            r_pre_img2 = pipeline.ingest_sync(p_pre_img2)
            asyncio.run(pipeline.process_ingest_side_effects(r_pre_img2, p_pre_img2))
            assert r_pre_img2.pending_media_attachment_id is not None
            self.clock.advance(20.0)
            p_q2 = _text_payload("补充第二张报错截图", msg_id="q-after-img-2", reader="r_pre")
            r_q2 = pipeline.ingest_sync(p_q2)
            assert r_q2.batch is not None
            store.flush_batch(r_q2.batch.batch_id)
            store.append_followup_to_staff_case(
                c2.case_id,
                merged_text="补充第二张报错截图",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            c2_after = store.get_staff_case_with_messages(c2.case_id)
            assert c2_after is not None
            c2_att_ids_after = [
                m["attachment"]["attachment_id"]
                for m in c2_after["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(
                c2_att_ids_after,
                [r_pre_img.pending_media_attachment_id, r_pre_img2.pending_media_attachment_id],
            )
        finally:
            store.close()

    def test_text_then_image_during_inflight_batch_attaches_on_case_and_stays_visible_on_auto_reply(self) -> None:
        # 1) Immediate mode (merge_enabled=False): text -> image during `processing` batch -> staff case
        store_imm = SupportStore(
            self.root / "img_after_text_imm.sqlite",
            merge_enabled=False,
            max_preempts=0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_imm = SupportPipeline(store_imm, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            q_imm = _text_payload("老师我借阅系统登录报错，截图发给您", msg_id="imm-q-1", reader="r_imm_case")
            r_q = pipe_imm.ingest_sync(q_imm)
            assert r_q.batch is not None
            self.assertEqual(r_q.batch.status, "processing")

            self.clock.advance(2.0)
            p_img = _image_payload(msg_id="imm-img-1", reader="r_imm_case")
            r_img = pipe_imm.ingest_sync(p_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img, p_img))
            self.assertIsNone(r_img.batch)
            self.assertIsNone(r_img.staff_case_id)
            assert r_img.pending_media_attachment_id is not None

            # Scheme A: batch text / generation / message_count remain pure text (AI never sees image)
            batch_mid = store_imm.get_batch(r_q.batch.batch_id)
            assert batch_mid is not None
            self.assertEqual(batch_mid.message_count, 1)
            self.assertEqual(batch_mid.generation, 1)
            self.assertEqual(batch_mid.merged_text, "老师我借阅系统登录报错，截图发给您")

            att_mid = store_imm.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_mid is not None
            self.assertEqual(att_mid["batch_id"], r_q.batch.batch_id)
            self.assertIsNone(att_mid["case_id"])

            self.clock.advance(2.0)
            store_imm.commit_batch_generation(
                r_q.batch.batch_id,
                expected_generation=r_q.batch.generation,
                route_stage="ready_for_triage",
            )
            case_imm = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_imm_case",
                summary="借阅系统登录报错",
                latest_message="老师我借阅系统登录报错，截图发给您",
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            detail_imm = store_imm.get_staff_case_with_messages(case_imm.case_id)
            assert detail_imm is not None
            att_ids_imm = [
                m["attachment"]["attachment_id"]
                for m in detail_imm["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(att_ids_imm, [r_img.pending_media_attachment_id])
            att_after = store_imm.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_after is not None
            self.assertEqual(att_after["case_id"], case_imm.case_id)

            # Inbox topic history for seq=1 includes the screenshot seq=2 (and vice versa)
            hist_q = store_imm.get_inbox_message_history(r_q.seq)
            assert hist_q is not None
            hist_seqs = [it["seq"] for it in hist_q["items"] if it["role"] == "reader"]
            self.assertEqual(hist_seqs, [r_q.seq, r_img.seq])

            # 2) Immediate mode queued batch (preempt_locked=1): image binds to latest queued batch
            q_lock_1 = _text_payload("第一个问题处理中", msg_id="imm-lock-1", reader="r_imm_queued")
            r_lock_1 = pipe_imm.ingest_sync(q_lock_1)
            assert r_lock_1.batch is not None
            self.clock.advance(1.0)
            q_lock_2 = _text_payload("第二个排队问题附图", msg_id="imm-lock-2", reader="r_imm_queued")
            r_lock_2 = pipe_imm.ingest_sync(q_lock_2)
            assert r_lock_2.batch is not None
            self.assertEqual(r_lock_2.batch.status, "queued")
            self.clock.advance(1.0)
            p_img_q = _image_payload(msg_id="imm-queued-img", reader="r_imm_queued")
            r_img_q = pipe_imm.ingest_sync(p_img_q)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img_q, p_img_q))
            assert r_img_q.pending_media_attachment_id is not None
            att_q = store_imm.get_media_attachment(r_img_q.pending_media_attachment_id)
            assert att_q is not None
            self.assertEqual(att_q["batch_id"], r_lock_2.batch.batch_id)

            # 3) Immediate mode auto-reply without creating a case must NOT hide the unseen image
            q_auto = _text_payload("图书馆几点开门？", msg_id="imm-auto-q", reader="r_imm_auto")
            r_auto = pipe_imm.ingest_sync(q_auto)
            assert r_auto.batch is not None
            self.clock.advance(1.0)
            p_auto_img = _image_payload(msg_id="imm-auto-img", reader="r_imm_auto")
            r_auto_img = pipe_imm.ingest_sync(p_auto_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_auto_img, p_auto_img))
            store_imm.commit_batch_generation(
                r_auto.batch.batch_id,
                expected_generation=r_auto.batch.generation,
                route_stage="ready_for_triage",
            )
            store_imm.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_imm_auto",
                trigger_kind="tier2_short",
                trigger_ref_id=r_auto.batch.batch_id,
                content="图书馆开馆时间为 08:00-22:00。",
                delivery_mode="direct_https",
                status="sent",
            )
            visible_seqs_imm = {
                row["seq"]
                for row in store_imm.list_librarian_inbox(limit=50, hide_auto_replied=True)
            }
            self.assertNotIn(r_auto.seq, visible_seqs_imm)
            self.assertIn(r_auto_img.seq, visible_seqs_imm)
            self.assertEqual(store_imm.count_librarian_inbox(hide_auto_replied=True), len(visible_seqs_imm))

            # 3b) Reopening a closed case via follow-up batch with post-text image also attaches screenshot
            store_imm.close_staff_case(case_imm.case_id, resolution_note="已处理", closed_by="lib1")
            self.clock.advance(10.0)
            q_reopen = _text_payload("刚才那个借阅系统登录报错还是出现，附新截图", msg_id="imm-reopen-q", reader="r_imm_case")
            r_reopen = pipe_imm.ingest_sync(q_reopen)
            assert r_reopen.batch is not None
            self.clock.advance(1.0)
            p_reopen_img = _image_payload(msg_id="imm-reopen-img", reader="r_imm_case")
            r_reopen_img = pipe_imm.ingest_sync(p_reopen_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_reopen_img, p_reopen_img))
            assert r_reopen_img.pending_media_attachment_id is not None
            store_imm.commit_batch_generation(
                r_reopen.batch.batch_id,
                expected_generation=r_reopen.batch.generation,
                route_stage="ready_for_triage",
            )
            reopened = store_imm.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="r_imm_case",
                merged_text="刚才那个借阅系统登录报错还是出现，附新截图",
                source_batch_id=r_reopen.batch.batch_id,
                source_event_seq=r_reopen.seq,
            )
            assert reopened is not None
            self.assertEqual(reopened.case_id, case_imm.case_id)
            reopened_detail = store_imm.get_staff_case_with_messages(case_imm.case_id)
            assert reopened_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in reopened_detail["messages"] if m["attachment"] is not None],
                [r_img.pending_media_attachment_id, r_reopen_img.pending_media_attachment_id],
            )
        finally:
            store_imm.close()

        # 4) Debounce mode (merge_enabled=True): images during `open` AND during post-flush triage,
        #    plus auto-reply with text->image->text keeping the unseen image visible
        store_db = SupportStore(
            self.root / "img_after_text_deb.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_db = SupportPipeline(store_db, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            q_d = _text_payload("馆际互借申请失败，马上发截图", msg_id="deb-q-1", reader="r_deb_case")
            r_qd = pipe_db.ingest_sync(q_d)
            assert r_qd.batch is not None
            self.assertEqual(r_qd.batch.status, "open")

            # Image 1 arrives during `open` debounce window
            self.clock.advance(1.0)
            p_d1 = _image_payload(msg_id="deb-img-1", reader="r_deb_case")
            r_d1 = pipe_db.ingest_sync(p_d1)
            asyncio.run(pipe_db.process_ingest_side_effects(r_d1, p_d1))
            assert r_d1.pending_media_attachment_id is not None

            # Debounce flushes batch -> LLM triage runs -> Image 2 arrives before case creation
            self.clock.advance(3.0)
            out_d = store_db.flush_batch(r_qd.batch.batch_id)
            assert out_d is not None
            self.assertEqual(out_d.batch.merged_text, "馆际互借申请失败，马上发截图")

            self.clock.advance(2.0)
            p_d2 = _image_payload(msg_id="deb-img-2", reader="r_deb_case")
            r_d2 = pipe_db.ingest_sync(p_d2)
            asyncio.run(pipe_db.process_ingest_side_effects(r_d2, p_d2))
            assert r_d2.pending_media_attachment_id is not None

            self.clock.advance(1.0)
            case_d = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_case",
                summary="馆际互借申请失败",
                latest_message=out_d.batch.merged_text or "",
                source_batch_id=r_qd.batch.batch_id,
                source_event_seq=r_qd.seq,
            )
            detail_d = store_db.get_staff_case_with_messages(case_d.case_id)
            assert detail_d is not None
            att_ids_d = [
                m["attachment"]["attachment_id"]
                for m in detail_d["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(
                att_ids_d,
                [r_d1.pending_media_attachment_id, r_d2.pending_media_attachment_id],
            )
            hist_d = store_db.get_inbox_message_history(r_qd.seq)
            assert hist_d is not None
            self.assertEqual(
                [it["seq"] for it in hist_d["items"] if it["role"] == "reader"],
                [r_qd.seq, r_d1.seq, r_d2.seq],
            )

            # Auto-reply on text -> image -> text in debounce mode must NOT hide the unseen image
            q_da1 = _text_payload("请问周末几点闭馆", msg_id="deb-auto-1", reader="r_deb_auto")
            r_da1 = pipe_db.ingest_sync(q_da1)
            assert r_da1.batch is not None
            self.clock.advance(1.0)
            p_da_img = _image_payload(msg_id="deb-auto-img", reader="r_deb_auto")
            r_da_img = pipe_db.ingest_sync(p_da_img)
            asyncio.run(pipe_db.process_ingest_side_effects(r_da_img, p_da_img))
            self.clock.advance(1.0)
            q_da2 = _text_payload("周日也是一样吗", msg_id="deb-auto-2", reader="r_deb_auto")
            r_da2 = pipe_db.ingest_sync(q_da2)
            assert r_da2.batch is not None
            self.assertEqual(r_da2.batch.batch_id, r_da1.batch.batch_id)

            store_db.flush_batch(r_da1.batch.batch_id)
            store_db.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_deb_auto",
                trigger_kind="preset_decision",
                trigger_ref_id=r_da1.batch.batch_id,
                content="周末闭馆时间均为 22:00。",
                delivery_mode="direct_https",
                status="sent",
            )
            visible_seqs_db = {
                row["seq"]
                for row in store_db.list_librarian_inbox(limit=50, hide_auto_replied=True)
            }
            self.assertNotIn(r_da1.seq, visible_seqs_db)
            self.assertNotIn(r_da2.seq, visible_seqs_db)
            self.assertIn(r_da_img.seq, visible_seqs_db)
        finally:
            store_db.close()

    def test_pre_emergency_image_and_link_auto_attach_within_window(self) -> None:
        store = SupportStore(
            self.root / "img_emergency.sqlite",
            merge_enabled=False,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            # 1) Photo + link sent within context_media_window_seconds before emergency text attach to case
            p_img = _image_payload(msg_id="emg-img-1", reader="r_emg")
            r_img = pipeline.ingest_sync(p_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_img, p_img))
            assert r_img.pending_media_attachment_id is not None
            self.assertIsNone(r_img.staff_case_id)

            self.clock.advance(2.0)
            p_link = _link_payload(
                msg_id="emg-link-1",
                reader="r_emg",
                title="楼层平面位置",
                url="https://lib.stu.edu.cn/map/3f",
            )
            r_link = pipeline.ingest_sync(p_link)
            self.assertIsNone(r_link.staff_case_id)

            self.clock.advance(1.0)
            p_bare_url = _text_payload("https://lib.stu.edu.cn/hazard/3f-pipe", msg_id="emg-url-1", reader="r_emg")
            r_bare_url = pipeline.ingest_sync(p_bare_url)
            self.assertEqual(r_bare_url.filter_decision.reason, "text_only_url")
            self.assertIsNone(r_bare_url.staff_case_id)

            self.clock.advance(2.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="emg-txt-1", reader="r_emg")
            r_emg = pipeline.ingest_sync(p_emg)
            self.assertEqual(r_emg.filter_decision.category, "emergency")
            assert r_emg.staff_case_id is not None

            detail = store.get_staff_case_with_messages(r_emg.staff_case_id)
            assert detail is not None
            self.assertEqual(detail["case_kind"], "emergency")
            self.assertEqual(detail["messages"][0]["content"], "三楼阅览室大量漏水了！")
            att_msgs = [m for m in detail["messages"] if m["attachment"] is not None]
            link_msgs = [m for m in detail["messages"] if m["link_meta"] is not None]
            self.assertEqual(len(att_msgs), 1)
            self.assertEqual(att_msgs[0]["attachment"]["attachment_id"], r_img.pending_media_attachment_id)
            self.assertEqual(att_msgs[0]["attachment"]["mime_type"], "image/jpeg")
            self.assertEqual(
                [m["link_meta"]["url"] for m in link_msgs],
                ["https://lib.stu.edu.cn/map/3f", "https://lib.stu.edu.cn/hazard/3f-pipe"],
            )

            att_row = store.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_row is not None
            self.assertEqual(att_row["case_id"], r_emg.staff_case_id)

            hist = store.get_inbox_message_history(r_emg.seq)
            assert hist is not None
            self.assertEqual(
                [it["seq"] for it in hist["items"] if it["role"] == "reader"],
                [r_img.seq, r_link.seq, r_bare_url.seq, r_emg.seq],
            )

            # Already-consumed image/link must NOT be re-attached to a later emergency case
            self.clock.advance(5.0)
            p_emg2 = _text_payload("二楼水管爆管了！", msg_id="emg-txt-2", reader="r_emg")
            r_emg2 = pipeline.ingest_sync(p_emg2)
            self.assertEqual(r_emg2.filter_decision.category, "emergency")
            assert r_emg2.staff_case_id is not None
            detail2 = store.get_staff_case_with_messages(r_emg2.staff_case_id)
            assert detail2 is not None
            self.assertEqual([m for m in detail2["messages"] if m["attachment"] is not None], [])
            self.assertEqual([m for m in detail2["messages"] if m["link_meta"] is not None], [])

            # 2) Image older than context_media_window_seconds is NOT attached to emergency case
            p_old_img = _image_payload(msg_id="emg-old-img", reader="r_emg_old")
            r_old_img = pipeline.ingest_sync(p_old_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_old_img, p_old_img))
            assert r_old_img.pending_media_attachment_id is not None

            self.clock.advance(181.0)
            p_emg_late = _text_payload("四楼有人晕倒了需要急救", msg_id="emg-txt-late", reader="r_emg_old")
            r_emg_late = pipeline.ingest_sync(p_emg_late)
            self.assertEqual(r_emg_late.filter_decision.category, "emergency")
            assert r_emg_late.staff_case_id is not None

            detail_late = store.get_staff_case_with_messages(r_emg_late.staff_case_id)
            assert detail_late is not None
            self.assertEqual([m for m in detail_late["messages"] if m["attachment"] is not None], [])
            old_att = store.get_media_attachment(r_old_img.pending_media_attachment_id)
            assert old_att is not None
            self.assertIsNone(old_att["case_id"])
        finally:
            store.close()

    def test_replied_case_within_continuity_window_does_not_hijack_new_batch_screenshot(self) -> None:
        # 1) Immediate mode: replied case within 24h + new-topic text + screenshot -> Case #1 untouched, Case #2 gets screenshot
        store_imm = SupportStore(
            self.root / "replied_no_hijack_imm.sqlite",
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            replied_continuity_window_seconds=24 * 3600.0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_imm = SupportPipeline(store_imm, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            case1 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_newtopic",
                summary="静音舱预约故障",
                latest_message="静音舱预约页面打不开",
            )
            self.assertTrue(
                store_imm.mark_staff_case_replied(case1.case_id, "已修复静音舱预约", operator_username="lib1")
            )
            self.clock.advance(2 * 3600.0)

            p_q2 = _text_payload("老师我借阅系统登录报错，截图发给您", msg_id="nt-q2", reader="r_newtopic")
            r_q2 = pipe_imm.ingest_sync(p_q2)
            assert r_q2.batch is not None
            self.clock.advance(2.0)

            p_img2 = _image_payload(msg_id="nt-img2", reader="r_newtopic")
            r_img2 = pipe_imm.ingest_sync(p_img2)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img2, p_img2))
            self.assertIsNone(r_img2.staff_case_id)
            assert r_img2.pending_media_attachment_id is not None

            # Case #1 stays replied with zero attachments
            case1_mid = store_imm.get_staff_case_with_messages(case1.case_id)
            assert case1_mid is not None
            self.assertEqual(case1_mid["status"], "replied")
            self.assertEqual([m for m in case1_mid["messages"] if m["attachment"] is not None], [])

            # Triage creates Case #2 for new_topic -> Case #2 receives screenshot
            store_imm.commit_batch_generation(
                r_q2.batch.batch_id,
                expected_generation=r_q2.batch.generation,
                route_stage="ready_for_triage",
            )
            case2 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_newtopic",
                summary="借阅系统登录报错",
                latest_message="老师我借阅系统登录报错，截图发给您",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            case2_detail = store_imm.get_staff_case_with_messages(case2.case_id)
            assert case2_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in case2_detail["messages"] if m["attachment"] is not None],
                [r_img2.pending_media_attachment_id],
            )
            case1_after = store_imm.get_staff_case_with_messages(case1.case_id)
            assert case1_after is not None
            self.assertEqual(case1_after["status"], "replied")
            self.assertEqual([m for m in case1_after["messages"] if m["attachment"] is not None], [])

            # 2) Same-topic follow-up text + screenshot while Case #3 is replied -> append_followup attaches screenshot to Case #3
            case3 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_followup",
                summary="账号被锁",
                latest_message="借书账号提示被锁",
            )
            self.assertTrue(
                store_imm.mark_staff_case_replied(case3.case_id, "请重试并提供报错截图", operator_username="lib1")
            )
            self.clock.advance(600.0)

            p_fq = _text_payload("还是不行，发您最新报错截图", msg_id="fu-q", reader="r_followup")
            r_fq = pipe_imm.ingest_sync(p_fq)
            assert r_fq.batch is not None
            self.clock.advance(2.0)

            p_fimg = _image_payload(msg_id="fu-img", reader="r_followup")
            r_fimg = pipe_imm.ingest_sync(p_fimg)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_fimg, p_fimg))
            self.assertIsNone(r_fimg.staff_case_id)
            assert r_fimg.pending_media_attachment_id is not None

            store_imm.commit_batch_generation(
                r_fq.batch.batch_id,
                expected_generation=r_fq.batch.generation,
                route_stage="ready_for_triage",
            )
            appended = store_imm.append_followup_to_staff_case(
                case3.case_id,
                merged_text="还是不行，发您最新报错截图",
                source_batch_id=r_fq.batch.batch_id,
                source_event_seq=r_fq.seq,
            )
            assert appended is not None
            case3_detail = store_imm.get_staff_case_with_messages(case3.case_id)
            assert case3_detail is not None
            self.assertEqual(case3_detail["status"], "open")
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in case3_detail["messages"] if m["attachment"] is not None],
                [r_fimg.pending_media_attachment_id],
            )

            # 3) Photo sent right after a brand-new emergency case attaches directly to emergency case even if an older batch is processing
            p_old_q = _text_payload("借阅规则怎么查？", msg_id="emg-older-q", reader="r_emg_newer")
            r_old_q = pipe_imm.ingest_sync(p_old_q)
            assert r_old_q.batch is not None
            self.clock.advance(2.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="emg-newer-txt", reader="r_emg_newer")
            r_emg = pipe_imm.ingest_sync(p_emg)
            assert r_emg.staff_case_id is not None
            self.clock.advance(1.0)
            p_emg_after_img = _image_payload(msg_id="emg-newer-img", reader="r_emg_newer")
            r_emg_after_img = pipe_imm.ingest_sync(p_emg_after_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_emg_after_img, p_emg_after_img))
            self.assertEqual(r_emg_after_img.staff_case_id, r_emg.staff_case_id)
        finally:
            store_imm.close()

        # 4) Debounce post-flush in-triage batch also prevents replied Case #1 from hijacking new-topic screenshot
        store_db = SupportStore(
            self.root / "replied_no_hijack_deb.sqlite",
            merge_enabled=True,
            defer_case_routing_to_triage=True,
            replied_continuity_window_seconds=24 * 3600.0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_db = SupportPipeline(store_db, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            c_old = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_nt",
                summary="静音舱预约故障",
                latest_message="静音舱预约异常",
            )
            self.assertTrue(
                store_db.mark_staff_case_replied(c_old.case_id, "已恢复正常", operator_username="lib1")
            )
            self.clock.advance(3600.0)

            p_dq = _text_payload("借阅系统报错，发图给老师看", msg_id="deb-nt-q", reader="r_deb_nt")
            r_dq = pipe_db.ingest_sync(p_dq)
            assert r_dq.batch is not None
            self.clock.advance(4.0)
            # Flushed into ready_for_triage while LLM triage is running (no triage_runs/outbound_replies yet)
            out_dq = store_db.flush_batch(r_dq.batch.batch_id)
            assert out_dq is not None
            self.assertEqual(out_dq.batch.status, "flushed")

            self.clock.advance(2.0)
            p_dimg = _image_payload(msg_id="deb-nt-img", reader="r_deb_nt")
            r_dimg = pipe_db.ingest_sync(p_dimg)
            asyncio.run(pipe_db.process_ingest_side_effects(r_dimg, p_dimg))
            self.assertIsNone(r_dimg.staff_case_id)
            assert r_dimg.pending_media_attachment_id is not None

            c_old_mid = store_db.get_staff_case_with_messages(c_old.case_id)
            assert c_old_mid is not None
            self.assertEqual(c_old_mid["status"], "replied")
            self.assertEqual([m for m in c_old_mid["messages"] if m["attachment"] is not None], [])

            c_new = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_nt",
                summary="借阅系统报错",
                latest_message="借阅系统报错，发图给老师看",
                source_batch_id=r_dq.batch.batch_id,
                source_event_seq=r_dq.seq,
            )
            c_new_detail = store_db.get_staff_case_with_messages(c_new.case_id)
            assert c_new_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in c_new_detail["messages"] if m["attachment"] is not None],
                [r_dimg.pending_media_attachment_id],
            )
        finally:
            store_db.close()

    def test_reclaim_uncased_image_after_auto_reply_clarification_or_emergency(self) -> None:
        store = SupportStore(
            self.root / "reclaim_img.sqlite",
            merge_enabled=False,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            # 1) Auto-replied batch -> image bound to batch #1 is reclaimed by next question's staff case
            p_q1 = _text_payload("图书馆几点开门？", msg_id="rec-auto-q1", reader="r_rec_auto")
            r_q1 = pipeline.ingest_sync(p_q1)
            assert r_q1.batch is not None
            self.clock.advance(1.0)
            p_img1 = _image_payload(msg_id="rec-auto-img1", reader="r_rec_auto")
            r_img1 = pipeline.ingest_sync(p_img1)
            asyncio.run(pipeline.process_ingest_side_effects(r_img1, p_img1))
            assert r_img1.pending_media_attachment_id is not None
            att1_mid = store.get_media_attachment(r_img1.pending_media_attachment_id)
            assert att1_mid is not None
            self.assertEqual(att1_mid["batch_id"], r_q1.batch.batch_id)

            self.clock.advance(2.0)
            store.commit_batch_generation(
                r_q1.batch.batch_id,
                expected_generation=r_q1.batch.generation,
                route_stage="ready_for_triage",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_rec_auto",
                trigger_kind="preset_exact",
                trigger_ref_id=r_q1.batch.batch_id,
                content="开馆时间 08:00-22:00。",
                delivery_mode="direct_https",
                status="sent",
            )

            self.clock.advance(5.0)
            p_q2 = _text_payload("顺便帮我看看上面截图里的登录报错", msg_id="rec-auto-q2", reader="r_rec_auto")
            r_q2 = pipeline.ingest_sync(p_q2)
            assert r_q2.batch is not None
            att1_rebound = store.get_media_attachment(r_img1.pending_media_attachment_id)
            assert att1_rebound is not None
            self.assertEqual(att1_rebound["batch_id"], r_q2.batch.batch_id)

            store.commit_batch_generation(
                r_q2.batch.batch_id,
                expected_generation=r_q2.batch.generation,
                route_stage="ready_for_triage",
            )
            case_auto = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_auto",
                summary="登录报错",
                latest_message="顺便帮我看看上面截图里的登录报错",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            detail_auto = store.get_staff_case_with_messages(case_auto.case_id)
            assert detail_auto is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_auto["messages"] if m["attachment"] is not None],
                [r_img1.pending_media_attachment_id],
            )

            # 2) In-flight normal batch -> hazard photo -> emergency reclaims photo and clears batch_id
            p_norm = _text_payload("图书馆今天开到几点？", msg_id="rec-emg-q1", reader="r_rec_emg")
            r_norm = pipeline.ingest_sync(p_norm)
            assert r_norm.batch is not None
            self.clock.advance(1.0)
            p_hazard = _image_payload(msg_id="rec-emg-img", reader="r_rec_emg")
            r_hazard = pipeline.ingest_sync(p_hazard)
            asyncio.run(pipeline.process_ingest_side_effects(r_hazard, p_hazard))
            assert r_hazard.pending_media_attachment_id is not None
            att_haz_mid = store.get_media_attachment(r_hazard.pending_media_attachment_id)
            assert att_haz_mid is not None
            self.assertEqual(att_haz_mid["batch_id"], r_norm.batch.batch_id)

            self.clock.advance(1.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="rec-emg-txt", reader="r_rec_emg")
            r_emg = pipeline.ingest_sync(p_emg)
            self.assertEqual(r_emg.filter_decision.category, "emergency")
            assert r_emg.staff_case_id is not None

            detail_emg = store.get_staff_case_with_messages(r_emg.staff_case_id)
            assert detail_emg is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_emg["messages"] if m["attachment"] is not None],
                [r_hazard.pending_media_attachment_id],
            )
            att_haz_after = store.get_media_attachment(r_hazard.pending_media_attachment_id)
            assert att_haz_after is not None
            self.assertEqual(att_haz_after["case_id"], r_emg.staff_case_id)
            self.assertIsNone(att_haz_after["batch_id"])

            # Even if the earlier normal batch later escalates to its own case, it must not steal the emergency photo
            store.commit_batch_generation(
                r_norm.batch.batch_id,
                expected_generation=r_norm.batch.generation,
                route_stage="ready_for_triage",
            )
            case_norm = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_emg",
                summary="开馆时间",
                latest_message="图书馆今天开到几点？",
                source_batch_id=r_norm.batch.batch_id,
                source_event_seq=r_norm.seq,
            )
            detail_norm = store.get_staff_case_with_messages(case_norm.case_id)
            assert detail_norm is not None
            self.assertEqual([m for m in detail_norm["messages"] if m["attachment"] is not None], [])

            # 3) A follow-up after a sent clarification can reclaim the screenshot for its staff case.
            p_c1 = _text_payload("老师帮我看看这个报错怎么回事", msg_id="rec-cl-q1", reader="r_rec_cl")
            r_c1 = pipeline.ingest_sync(p_c1)
            assert r_c1.batch is not None
            self.clock.advance(1.0)
            p_cimg = _image_payload(msg_id="rec-cl-img", reader="r_rec_cl")
            r_cimg = pipeline.ingest_sync(p_cimg)
            asyncio.run(pipeline.process_ingest_side_effects(r_cimg, p_cimg))
            assert r_cimg.pending_media_attachment_id is not None

            self.clock.advance(2.0)
            store.commit_batch_generation(
                r_c1.batch.batch_id,
                expected_generation=r_c1.batch.generation,
                route_stage="ready_for_triage",
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="r_rec_cl", trigger_kind="clarify",
                trigger_ref_id=r_c1.batch.batch_id, content="请问您是在哪个系统遇到的报错？",
                delivery_mode="direct_https", status="sent",
            )

            self.clock.advance(15.0)
            p_c2 = _text_payload("是借阅系统登录提示账号异常", msg_id="rec-cl-q2", reader="r_rec_cl")
            r_c2 = pipeline.ingest_sync(p_c2)
            assert r_c2.batch is not None
            store.commit_batch_generation(
                r_c2.batch.batch_id,
                expected_generation=r_c2.batch.generation,
                route_stage="ready_for_triage",
            )
            case_cl = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_cl",
                summary="借阅系统账号异常",
                latest_message="是借阅系统登录提示账号异常",
                source_batch_id=r_c2.batch.batch_id,
                source_event_seq=r_c2.seq,
            )
            detail_cl = store.get_staff_case_with_messages(case_cl.case_id)
            assert detail_cl is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_cl["messages"] if m["attachment"] is not None],
                [r_cimg.pending_media_attachment_id],
            )
            att_cl = store.get_media_attachment(r_cimg.pending_media_attachment_id)
            assert att_cl is not None
            self.assertEqual(att_cl["case_id"], case_cl.case_id)
            self.assertEqual(att_cl["batch_id"], r_c2.batch.batch_id)
        finally:
            store.close()

    def test_inbox_and_images_survive_upgrade_restore_and_maintenance_until_admin_clear(self) -> None:
        db = self.root / "history.sqlite"
        backup = self.root / "legacy.sqlite"
        with SupportStore(db, clock=self.clock, retention_seconds=7 * 86400) as legacy:
            pipeline = SupportPipeline(legacy, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
            payload = _image_payload(msg_id="legacy-image", reader="image-reader")
            image = pipeline.ingest_sync(payload)
            asyncio.run(pipeline.process_ingest_side_effects(image, payload))
            name = legacy.get_media_attachment(image.pending_media_attachment_id)["storage_name"]
            legacy.export_sqlite_backup(backup)

        self.clock.advance(365 * 86400)
        with SupportStore(db, clock=self.clock) as store:
            for source in ("upgrade", "restore"):
                with self.subTest(source=source):
                    if source == "restore":
                        store.restore_from_sqlite(backup, sync_media=True, media_files={name: _PNG_BYTES})
                    pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
                    text = pipeline.ingest_sync(_text_payload("续借咨询", msg_id="new-text"))
                    payload = _image_payload(msg_id="new-image", reader="new-reader")
                    new_image = pipeline.ingest_sync(payload)
                    asyncio.run(pipeline.process_ingest_side_effects(new_image, payload))
                    self.clock.advance(365 * 86400)
                    asyncio.run(pipeline.purge_expired_now())
                    self.assertEqual({row["seq"] for row in store.list_librarian_inbox()}, {image.seq, text.seq, new_image.seq})
                    for event in (image, new_image):
                        history = store.get_inbox_message_history(event.seq)
                        self.assertFalse(history["reply_quota"]["can_reply"])
                        attachment = store.get_media_attachment(event.pending_media_attachment_id)
                        self.assertEqual(store.media_store.read_bytes(attachment["storage_name"]), _PNG_BYTES)
                    store.clear_operational_history()
                    self.assertEqual(store.list_librarian_inbox(), [])
                    self.assertEqual(store.media_store.list_existing_files(), [])

    def test_purge_expired_events_and_clear_history_delete_disk_files(self) -> None:
        store = SupportStore(
            self.root / "purge_media.sqlite",
            retention_seconds=100.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            assert store.media_store is not None
            # Image 1 at t=0 (expires at t=100)
            p1 = _image_payload(msg_id="p-img-1", reader="r_p1")
            r1 = pipeline.ingest_sync(p1)
            asyncio.run(pipeline.process_ingest_side_effects(r1, p1))
            assert r1.pending_media_attachment_id is not None
            f1 = store.get_media_attachment(r1.pending_media_attachment_id)["storage_name"]  # type: ignore[index]

            # Advance 60s -> Image 2 at t=60 (expires at t=160)
            self.clock.advance(60.0)
            p2 = _image_payload(msg_id="p-img-2", reader="r_p2")
            r2 = pipeline.ingest_sync(p2)
            asyncio.run(pipeline.process_ingest_side_effects(r2, p2))
            assert r2.pending_media_attachment_id is not None
            f2 = store.get_media_attachment(r2.pending_media_attachment_id)["storage_name"]  # type: ignore[index]

            self.assertTrue(store.media_store.exists(f1))
            self.assertTrue(store.media_store.exists(f2))

            # Advance to t=120 -> Image 1 expired, Image 2 still retained
            self.clock.advance(60.0)
            deleted = store.purge_expired_events()
            self.assertEqual(deleted, 1)
            self.assertIsNone(store.get_media_attachment(r1.pending_media_attachment_id))
            self.assertFalse(store.media_store.exists(f1))
            self.assertIsNotNone(store.get_media_attachment(r2.pending_media_attachment_id))
            self.assertTrue(store.media_store.exists(f2))

            # clear_operational_history removes remaining DB rows AND disk files
            cleared = store.clear_operational_history()
            self.assertEqual(cleared["media_attachments"], 1)
            self.assertFalse(store.media_store.exists(f2))
            self.assertEqual(store.media_store.list_existing_files(), [])
        finally:
            store.close()


    def test_purge_commit_failure_preserves_media(self) -> None:
        db = self.root / "purge_commit_failure.sqlite"
        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            saved = media.save_bytes(_PNG_BYTES)
            attachment_id = store.create_outbound_image_attachment(
                account_id="account", reader_id="reader", mime_type=saved.mime_type,
                byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
            )
            self.clock.advance(11)

            def deny_commit(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            store._conn.set_authorizer(deny_commit)
            try:
                with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
                    store.purge_expired_events()
            finally:
                store._conn.set_authorizer(None)

        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            self.assertEqual(store.get_media_attachment(attachment_id)["fetch_status"], "ready")
            self.assertEqual(media.read_bytes(saved.storage_name), _PNG_BYTES)
            store.purge_expired_events()
            self.assertIsNone(store.get_media_attachment(attachment_id))
            self.assertFalse(media.exists(saved.storage_name))

    def test_purge_media_retry_after_restart(self) -> None:
        for phase in ("before_unlink", "after_unlink"):
            with self.subTest(phase=phase):
                db = self.root / phase / "support.sqlite"
                with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
                    media = store.media_store
                    assert media is not None
                    saved = media.save_bytes(_PNG_BYTES)
                    attachment_id = store.create_outbound_image_attachment(
                        account_id="account", reader_id="reader", mime_type=saved.mime_type,
                        byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
                    )
                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
import sys
from support_backend.db import SupportStore

with SupportStore(sys.argv[1], retention_seconds=10) as store:
    delete_files = store.media_store.delete_files
    def interrupt(storage_names):
        if sys.argv[3] == 'after_unlink':
            delete_files(storage_names)
        os._exit(76)
    store.media_store.delete_files = interrupt
    store.purge_expired_events(now_epoch=float(sys.argv[2]))
""", str(db), str(self.clock() + 11), phase],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)
                self.assertEqual(media.exists(saved.storage_name), phase == "before_unlink")
                with SupportStore(db, retention_seconds=0, clock=self.clock) as store:
                    attachment = store.get_media_attachment(attachment_id)
                    self.assertIsNotNone(attachment)
                    self.assertTrue(attachment["fetch_error"].startswith("purge_pending:"))
                    self.assertEqual(
                        media.read_bytes(saved.storage_name),
                        _PNG_BYTES if phase == "before_unlink" else None,
                    )
                    store.purge_expired_events()
                    self.assertIsNone(store.get_media_attachment(attachment_id))
                    self.assertFalse(media.exists(saved.storage_name))

    def test_purge_keeps_failed_media_for_retry_after_reopen(self) -> None:
        db = self.root / "retry_media.sqlite"
        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
            attachments = []
            for reader in ("blocked", "removable"):
                payload = _image_payload(msg_id=reader, reader=reader)
                image = pipeline.ingest_sync(payload)
                asyncio.run(pipeline.process_ingest_side_effects(image, payload))
                attachments.append(store.get_media_attachment(image.pending_media_attachment_id))
            blocked, removable = attachments
            blocked_path = media.root_dir / blocked["storage_name"]
            unlink = Path.unlink

            def fail_unlink(path: Path, missing_ok: bool = False) -> None:
                if path == blocked_path:
                    raise PermissionError("image is locked")
                unlink(path, missing_ok=missing_ok)

            self.clock.advance(11)
            with patch.object(Path, "unlink", fail_unlink):
                with self.assertRaisesRegex(PermissionError, "image is locked"):
                    store.purge_expired_events()
            self.assertEqual(blocked_path.read_bytes(), _PNG_BYTES)
            self.assertIsNotNone(store.get_media_attachment(blocked["attachment_id"]))
            self.assertIsNone(store.get_media_attachment(removable["attachment_id"]))
            self.assertFalse(media.exists(removable["storage_name"]))
            self.assertEqual(store.history_table_counts()["inbound_events"], 1)

        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            self.assertEqual(store.purge_expired_events(), 1)
            self.assertIsNone(store.get_media_attachment(blocked["attachment_id"]))
            self.assertFalse(blocked_path.exists())

    def test_purge_only_removes_unreferenced_managed_regular_files(self) -> None:
        with SupportStore(self.root / "media_boundaries.sqlite", retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            shared = media.save_bytes(_PNG_BYTES)
            pending = media.save_bytes(_PNG_BYTES)
            outside = self.root / ("1" * 32 + ".png")
            outside.write_bytes(_PNG_BYTES)
            linked = media.root_dir / ("2" * 32 + ".png")
            linked.symlink_to(outside)
            directory = media.root_dir / ("3" * 32 + ".png")
            directory.mkdir()
            unrelated = media.root_dir / "administrator.png"
            unrelated.write_bytes(_PNG_BYTES)

            def attach(name: str) -> int:
                return store.create_outbound_image_attachment(
                    account_id="account", reader_id="reader", mime_type=shared.mime_type,
                    byte_size=shared.byte_size, storage_name=name, sha256=shared.sha256,
                )

            expired = [attach(name) for name in (
                shared.storage_name, f"../{outside.name}", linked.name, directory.name,
                unrelated.name, "4" * 32 + ".png",
            )]
            self.clock.advance(6)
            live_id = attach(shared.storage_name)
            self.clock.advance(5)
            store.purge_expired_events()

            for att_id in expired:
                self.assertIsNone(store.get_media_attachment(att_id))
            self.assertIsNotNone(store.get_media_attachment(live_id))
            self.assertEqual(media.read_bytes(shared.storage_name), _PNG_BYTES)
            self.assertEqual(media.read_bytes(pending.storage_name), _PNG_BYTES)
            self.assertEqual(outside.read_bytes(), _PNG_BYTES)
            self.assertTrue(linked.is_symlink())
            self.assertTrue(directory.is_dir())
            self.assertEqual(unrelated.read_bytes(), _PNG_BYTES)


class OutboundImageAndMultimodalReplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_deliver_staff_image_and_multimodal_replies_and_quota(self) -> None:
        store = SupportStore(self.root / "outbound.sqlite", clock=self.clock)
        text_calls: list[tuple[str, str]] = []
        image_calls: list[tuple[str, int, str, str]] = []
        image_should_fail = False

        def fake_send_text(reader_id: str, content: str) -> dict[str, Any]:
            text_calls.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 25}

        def fake_send_image(
            reader_id: str, image_bytes: bytes, filename: str, mime_type: str
        ) -> dict[str, Any]:
            image_calls.append((reader_id, len(image_bytes), filename, mime_type))
            if image_should_fail:
                return {"ok": False, "errcode": 45047, "errmsg": "out of response count limit", "duration_ms": 30}
            return {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wx_out_media_99", "duration_ms": 40}

        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send_text,
            send_image_fn=fake_send_image,
        )
        try:
            # Reader sends inbound message to open 48h window (quota = 5)
            q_p = _text_payload("请问二楼自习室怎么走？", msg_id="out-q1", reader="r_out")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_out",
                summary="二楼路线",
                latest_message=q_p["content"],
                source_batch_id=ing.batch.batch_id if ing.batch else None,
                source_event_seq=ing.seq,
            )

            q_init = store.get_reader_reply_quota("gh_lib", "r_out")
            self.assertEqual(q_init["remaining_quota"], 5)
            self.assertEqual(q_init["quota_remaining"], 5)

            # 1) Reject invalid bytes / WebP for WeChat outbound without calling send_image_fn
            bad_res = asyncio.run(
                pipeline.deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    image_bytes=_WEBP_BYTES,
                    filename="map.webp",
                    operator_username="lib1",
                )
            )
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["errmsg"], "unsupported_wechat_outbound_format")
            self.assertIsNone(bad_res["reply_id"])
            self.assertIsNone(bad_res["attachment_id"])
            self.assertEqual(len(image_calls), 0)

            # 2) Empty multimodal reply returns empty_reply
            empty_res = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="   ",
                    image_bytes=None,
                )
            )
            self.assertFalse(empty_res["ok"])
            self.assertFalse(empty_res["partial_sent"])
            self.assertEqual(empty_res["sent_count"], 0)
            self.assertEqual(empty_res["errmsg"], "empty_reply")

            # 3) Text-only multimodal reply -> sent_count=1, remaining_quota=4
            self.clock.advance(5.0)
            res_text = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="请从大厅主楼梯上二楼右转。",
                    image_bytes=None,
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_text["ok"])
            self.assertFalse(res_text["partial_sent"])
            self.assertEqual(res_text["sent_count"], 1)
            self.assertIsNotNone(res_text["text_result"])
            self.assertIsNone(res_text["image_result"])
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 4)

            # 4) Image-only multimodal reply on staff case -> sent_count=1, remaining_quota=3
            self.clock.advance(5.0)
            res_img = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=case.case_id,
                    text="",
                    image_bytes=_PNG_BYTES,
                    image_filename="floor2.png",
                    operator_username="lib1",
                    trigger_kind="staff_case_reply",
                    case_id=case.case_id,
                )
            )
            self.assertTrue(res_img["ok"])
            self.assertFalse(res_img["partial_sent"])
            self.assertEqual(res_img["sent_count"], 1)
            self.assertIsNone(res_img["text_result"])
            assert res_img["image_result"] is not None
            att_id = res_img["image_result"]["attachment_id"]
            self.assertIsNotNone(att_id)
            case_after_image_reply = store.get_staff_case_target(case.case_id)
            assert case_after_image_reply is not None
            self.assertEqual(case_after_image_reply["status"], "replied")
            att_row = store.get_media_attachment(att_id)
            assert att_row is not None
            self.assertEqual(att_row["direction"], "outbound")
            self.assertEqual(att_row["reply_id"], res_img["image_result"]["reply_id"])
            self.assertEqual(att_row["case_id"], case.case_id)
            self.assertEqual(att_row["wechat_media_id"], "wx_out_media_99")
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 3)

            # Verify inbox & case & history expose outbound image attachment cleanly and deduplicated
            case_detail = store.get_staff_case_with_messages(case.case_id)
            assert case_detail is not None
            staff_case_imgs = [
                m for m in case_detail["messages"]
                if m["sender_role"] == "staff" and m["attachment"] is not None
            ]
            self.assertEqual(len(staff_case_imgs), 1)
            self.assertEqual(staff_case_imgs[0]["content"], "[图片回复]")
            self.assertEqual(staff_case_imgs[0]["attachment"]["attachment_id"], att_id)

            hist = store.get_inbox_message_history(ing.seq)
            assert hist is not None
            self.assertEqual(hist["reply_quota"]["remaining_quota"], 3)
            staff_hist_imgs = [
                it for it in hist["items"]
                if it["role"] == "staff" and it["attachment"] is not None
            ]
            self.assertEqual(len(staff_hist_imgs), 1)

            inbox_row = store.list_librarian_inbox(limit=10)[0]
            img_staff_reps = [r for r in inbox_row["staff_replies"] if r["msg_type"] == "image"]
            self.assertEqual(len(img_staff_reps), 1)
            self.assertEqual(img_staff_reps[0]["attachment"]["attachment_id"], att_id)

            # 5) Text + Image multimodal reply -> sent_count=2, remaining_quota=1
            self.clock.advance(5.0)
            res_both = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="附上平面图供参考",
                    image_bytes=_JPEG_BYTES,
                    image_filename="map.jpg",
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_both["ok"])
            self.assertFalse(res_both["partial_sent"])
            self.assertEqual(res_both["sent_count"], 2)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 1)

            # 6) Partial failure (text succeeds, image fails) -> ok=False, partial_sent=True, sent_count=1, quota=0
            image_should_fail = True
            self.clock.advance(5.0)
            res_partial = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="最后一条文字提示",
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_partial["ok"])
            self.assertTrue(res_partial["partial_sent"])
            self.assertEqual(res_partial["sent_count"], 1)
            assert res_partial["text_result"] is not None and res_partial["text_result"]["ok"]
            assert res_partial["image_result"] is not None and not res_partial["image_result"]["ok"]
            self.assertIn("wechat_api_rejected", res_partial["errmsg"])

            q_zero = store.get_reader_reply_quota("gh_lib", "r_out")
            self.assertEqual(q_zero["sent_in_window"], 5)
            self.assertEqual(q_zero["remaining_quota"], 0)
            self.assertFalse(q_zero["can_reply"])

            # 7) Window expiry -> remaining_quota=0 even when sent_in_window < 5
            q_fresh_p = _text_payload("测试窗口过期", msg_id="win-exp-1", reader="r_exp")
            store.ingest_event(q_fresh_p, classify_message("text", q_fresh_p["content"]))
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_exp")["remaining_quota"], 5)
            self.clock.advance(48 * 3600 + 10)
            q_exp = store.get_reader_reply_quota("gh_lib", "r_exp")
            self.assertFalse(q_exp["can_reply"])
            self.assertEqual(q_exp["remaining_quota"], 0)

            # 8) Missing send_image_fn records failed outbound_replies row cleanly
            pipe_no_img = SupportPipeline(store, send_text_fn=fake_send_text, send_image_fn=None)
            res_no_fn = asyncio.run(
                pipe_no_img.deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_no_fn["ok"])
            self.assertEqual(res_no_fn["errmsg"], "send_client_unavailable")
            self.assertIsNotNone(res_no_fn["reply_id"])
            self.assertIsNone(res_no_fn["attachment_id"])
        finally:
            store.close()

    def test_deliver_staff_multimodal_reply_multiple_images_and_partial_failure(self) -> None:
        store = SupportStore(self.root / "outbound_multi.sqlite", clock=self.clock)
        try:
            q_p = _text_payload("多图测试提问", msg_id="multi-img-q-1", reader="r_multi")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            sent_texts: list[str] = []
            sent_imgs: list[tuple[str, str]] = []
            fail_on_call = 0
            raise_on_call = 0

            def fake_text(to_user: str, content: str) -> dict[str, Any]:
                sent_texts.append(content)
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

            def fake_img(to_user: str, raw: bytes, filename: str, mime: str) -> dict[str, Any]:
                sent_imgs.append((filename, mime))
                if raise_on_call > 0 and len(sent_imgs) == raise_on_call:
                    raise TimeoutError("send timeout")
                if fail_on_call > 0 and len(sent_imgs) == fail_on_call:
                    return {"ok": False, "errcode": 45047, "errmsg": "send failed", "duration_ms": 5, "mode": "direct_https"}
                return {
                    "ok": True,
                    "errcode": 0,
                    "errmsg": "ok",
                    "duration_ms": 7,
                    "mode": "direct_https",
                    "wechat_media_id": f"wm_{len(sent_imgs)}",
                }

            pipeline = SupportPipeline(store, send_text_fn=fake_text, send_image_fn=fake_img)

            # 1) 1 text + 2 images -> expected_count=3, sent_count=3
            res_3 = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_multi",
                    trigger_ref_id=ing.seq,
                    text="请看以下两张指引图",
                    images=[("p1.png", _PNG_BYTES), ("p2.jpg", _JPEG_BYTES)],
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_3["ok"])
            self.assertFalse(res_3["partial_sent"])
            self.assertEqual(res_3["expected_count"], 3)
            self.assertEqual(res_3["sent_count"], 3)
            self.assertEqual(len(res_3["image_results"]), 2)
            self.assertEqual(res_3["image_result"], res_3["image_results"][0])
            for idx, expected_mid in enumerate(("wm_1", "wm_2")):
                att = store.get_media_attachment(res_3["image_results"][idx]["attachment_id"])
                assert att is not None
                self.assertEqual(att["wechat_media_id"], expected_mid)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_multi")["remaining_quota"], 2)

            # 2) Pure 2 images where 2nd fails -> partial_sent=True, sent_count=1/2
            fail_on_call = 4  # 4th overall image call (2nd in this batch)
            res_part = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_multi",
                    trigger_ref_id=ing.seq,
                    text="",
                    images=[("p3.png", _PNG_BYTES), ("p4.gif", _GIF_BYTES)],
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_part["ok"])
            self.assertTrue(res_part["partial_sent"])
            self.assertEqual(res_part["expected_count"], 2)
            self.assertEqual(res_part["sent_count"], 1)
            self.assertEqual(len(res_part["image_results"]), 2)
            self.assertTrue(res_part["image_results"][0]["ok"])
            self.assertFalse(res_part["image_results"][1]["ok"])
            att_part = store.get_media_attachment(res_part["image_results"][0]["attachment_id"])
            assert att_part is not None
            self.assertEqual(att_part["wechat_media_id"], "wm_3")
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_multi")["remaining_quota"], 1)

            # An upload exception occurs before custom/send, so it is a known failure.
            unknown_payload = _text_payload("未知结果测试", msg_id="multi-img-unknown", reader="r_unknown")
            unknown_event = store.ingest_event(
                unknown_payload, classify_message("text", unknown_payload["content"])
            )
            upload_calls: list[int] = []

            def fail_upload(
                to_user: str, raw: bytes, filename: str, mime: str, *, before_send
            ) -> dict[str, Any]:
                upload_calls.append(1)
                raise TimeoutError("upload timeout")

            upload_failure = asyncio.run(
                SupportPipeline(store, send_image_fn=fail_upload).deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_unknown",
                    trigger_ref_id=unknown_event.seq,
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertEqual(upload_calls, [1])
            self.assertEqual(upload_failure["status"], "failed")
            upload_row = store._conn.execute(
                "SELECT status FROM outbound_replies WHERE reply_id = ?",
                (upload_failure["reply_id"],),
            ).fetchone()
            self.assertEqual(upload_row["status"], "failed")

            # A send exception is unknown, and image is attempted only once.
            raise_on_call = 5
            res_unknown = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_unknown",
                    trigger_ref_id=unknown_event.seq,
                    text="发送结果可能未知",
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_unknown["ok"])
            self.assertEqual(res_unknown["status"], "unknown")
            self.assertEqual(res_unknown["unknown_count"], 1)
            self.assertEqual(res_unknown["sent_count"], 1)
            assert res_unknown["image_result"] is not None
            self.assertEqual(res_unknown["image_result"]["status"], "unknown")
            self.assertEqual(len(sent_imgs), 5)
            unknown_row = store._conn.execute(
                "SELECT status FROM outbound_replies WHERE reply_id = ?",
                (res_unknown["image_result"]["reply_id"],),
            ).fetchone()
            self.assertEqual(unknown_row["status"], "unknown")
        finally:
            store.close()

    def test_partial_multimodal_case_reply_keeps_open_case_in_todo(self) -> None:
        store = SupportStore(self.root / "partial_case_reply.sqlite", clock=self.clock)
        image_calls = 0

        def fake_img(to_user: str, raw: bytes, filename: str, mime: str) -> dict[str, Any]:
            nonlocal image_calls
            image_calls += 1
            if image_calls == 2:
                return {"ok": False, "errcode": 45047, "errmsg": "send failed"}
            return {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wm_first"}

        try:
            payload = _text_payload("请查看这两张图", msg_id="partial-case-q", reader="r_partial_case")
            ing = store.ingest_event(payload, classify_message("text", payload["content"]))
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_partial_case",
                summary="图片说明",
                latest_message=payload["content"],
                source_event_seq=ing.seq,
            )
            pipeline = SupportPipeline(store, send_image_fn=fake_img)
            self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")  # type: ignore[index]

            result = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_partial_case",
                    trigger_ref_id=case.case_id,
                    images=[("first.png", _PNG_BYTES), ("second.jpg", _JPEG_BYTES)],
                    trigger_kind="staff_case_reply",
                    case_id=case.case_id,
                    operator_username="lib1",
                )
            )

            self.assertFalse(result["ok"])
            self.assertTrue(result["partial_sent"])
            self.assertEqual(result["sent_count"], 1)
            self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")  # type: ignore[index]
            self.assertIn(case.case_id, [item["case_id"] for item in store.list_staff_cases(status="open")])
        finally:
            store.close()

    def test_deliver_staff_image_reply_media_id_key_precedence_and_fallback(self) -> None:
        store = SupportStore(self.root / "outbound_media_id_keys.sqlite", clock=self.clock)
        responses = iter(
            [
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "  wx_primary_1  "},
                {"ok": True, "errcode": 0, "errmsg": "ok", "media_id": "  wx_legacy_2  "},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wx_wins_3", "media_id": "wx_ignored_3"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "   ", "media_id": "wx_fallback_4"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": 12345, "media_id": "wx_fallback_5"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": 12345},
            ]
        )
        expected = [
            "wx_primary_1",
            "wx_legacy_2",
            "wx_wins_3",
            "wx_fallback_4",
            "wx_fallback_5",
            "",
        ]

        def fake_send_image(
            reader_id: str, image_bytes: bytes, filename: str, mime_type: str
        ) -> dict[str, Any]:
            return next(responses)

        pipeline = SupportPipeline(store, send_image_fn=fake_send_image)
        try:
            q_p = _text_payload("图片 media_id 兼容测试", msg_id="mid-key-q-1", reader="r_mid")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            for idx, want_mid in enumerate(expected):
                res = asyncio.run(
                    pipeline.deliver_staff_image_reply(
                        account_id="gh_lib",
                        reader_id="r_mid",
                        trigger_ref_id=ing.seq,
                        image_bytes=_PNG_BYTES,
                        filename=f"img_{idx}.png",
                        operator_username="lib1",
                    )
                )
                self.assertTrue(res["ok"])
                att = store.get_media_attachment(res["attachment_id"])
                assert att is not None
                self.assertEqual(att["wechat_media_id"], want_mid)
        finally:
            store.close()

    def test_update_media_attachment_fetched_guards_and_stop_cancels_inflight_media_tasks(self) -> None:
        store = SupportStore(self.root / "media_guards.sqlite", clock=self.clock)
        try:
            assert store.media_store is not None
            p1 = _image_payload(msg_id="guard-img-1", media_id="wx_guard_1", reader="r_guard_1")
            r1 = store.ingest_event(p1, classify_message("image", ""))
            assert r1.pending_media_attachment_id is not None
            att_id = r1.pending_media_attachment_id
            epoch0 = store.maintenance_epoch

            # Wrong epoch / wrong event_seq / wrong wechat_media_id must be rejected
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0 + 1,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq + 99,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_wrong_media",
                )
            )

            # Matching pending row succeeds once, then subsequent overwrite is rejected (no longer 'pending')
            self.assertTrue(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="b" * 32 + ".png",
                    sha256="b" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/jpeg",
                    byte_size=99,
                    storage_name="c" * 32 + ".jpg",
                    sha256="c" * 64,
                )
            )
            att = store.get_media_attachment(att_id)
            assert att is not None
            self.assertEqual(att["storage_name"], "b" * 32 + ".png")

            # Outbound attachment rows cannot be overwritten by update_media_attachment_fetched
            out_id = store.create_outbound_image_attachment(
                account_id="gh_lib",
                reader_id="r_guard_1",
                mime_type="image/png",
                byte_size=0,
                storage_name="",
                sha256="",
                fetch_status="pending",
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    out_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="d" * 32 + ".png",
                    sha256="d" * 64,
                )
            )

            # If DB row changes mid-download (e.g. flipped away from pending), newly saved file is immediately deleted
            p2 = _image_payload(msg_id="guard-img-2", media_id="wx_guard_2", reader="r_guard_2")
            r2 = store.ingest_event(p2, classify_message("image", ""))
            assert r2.pending_media_attachment_id is not None
            fetch_started = threading.Event()
            allow_return = threading.Event()

            def _fetch_then_conflict(_mid: str, _url: str) -> bytes:
                fetch_started.set()
                allow_return.wait(timeout=5.0)
                return _PNG_BYTES

            pipeline = SupportPipeline(store, fetch_media_fn=_fetch_then_conflict)

            async def _run_orphan_cleanup() -> None:
                bg = asyncio.create_task(pipeline.process_ingest_side_effects(r2, p2))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                store.update_media_attachment_fetched(
                    r2.pending_media_attachment_id,  # type: ignore[arg-type]
                    status="failed",
                    error="preempted",
                )
                allow_return.set()
                await bg

            asyncio.run(_run_orphan_cleanup())
            self.assertEqual(store.media_store.list_existing_files(), [])

            # pipeline.stop() drains/cancels tracked in-flight media download tasks
            p3 = _image_payload(msg_id="guard-img-3", media_id="wx_guard_3", reader="r_guard_3")
            r3 = store.ingest_event(p3, classify_message("image", ""))
            assert r3.pending_media_attachment_id is not None
            fetch_started.clear()
            allow_return.clear()

            async def _run_stop_cancels_media() -> None:
                bg = asyncio.create_task(pipeline.process_ingest_side_effects(r3, p3))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                self.assertEqual(len(pipeline._media_tasks), 1)
                await pipeline.stop(drain_timeout_seconds=0.05)
                self.assertEqual(pipeline._media_tasks, set())
                allow_return.set()
                await bg

            asyncio.run(_run_stop_cancels_media())
            self.assertEqual(store.media_store.list_existing_files(), [])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
