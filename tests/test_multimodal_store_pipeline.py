"""Comprehensive tests for Schema v10, multimodal link/image storage/routing, and pipeline media delivery."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from typing import Any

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

    def test_link_context_routing_active_batch_clarification_and_staff_case(self) -> None:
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

            # 2) Active clarification
            store_db.set_active_clarification(
                account_id="gh_lib",
                reader_id="r_clarify",
                original_batch_id=None,
                original_question="打不开",
                clarify_prompt="请发一下具体网址",
                ttl_seconds=600.0,
            )
            bare_cl = _text_payload("https://lib.stu.edu.cn/seat", msg_id="lc-1", reader="r_clarify")
            res_cl = store_db.ingest_event(bare_cl, classify_message("text", bare_cl["content"]))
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

            # 5) Replied case BEYOND continuity window -> isolated link stays silent
            self.assertTrue(store_db.mark_staff_case_replied(open_case.case_id, "再次回复", operator_username="lib1"))
            self.clock.advance(4000.0)
            lp_stale = _link_payload(msg_id="lcase-stale", reader="r_case", url="https://lib.stu.edu.cn/err3")
            res_stale = store_db.ingest_event(lp_stale, classify_message("link", ""))
            self.assertIsNone(res_stale.staff_case_id)
            self.assertIsNone(res_stale.batch)
            self.assertEqual(store_db.get_staff_case_with_messages(open_case.case_id)["status"], "replied")  # type: ignore[index]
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
            self.assertTrue(
                store.mark_staff_case_replied(
                    case.case_id,
                    "",
                    operator_username="lib1",
                    attachment_id=att_id,
                )
            )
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
            self.assertIn("out of response count limit", res_partial["errmsg"])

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

            def fake_text(to_user: str, content: str) -> dict[str, Any]:
                sent_texts.append(content)
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

            def fake_img(to_user: str, raw: bytes, filename: str, mime: str) -> dict[str, Any]:
                sent_imgs.append((filename, mime))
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


if __name__ == "__main__":
    unittest.main()
