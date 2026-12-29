from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest
from typing import Any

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

class _ImageSchemeAAndRetentionTestsSupport(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()
