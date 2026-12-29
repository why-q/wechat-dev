"""Comprehensive tests for Schema v10, multimodal link/image storage/routing, and pipeline media delivery."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.db import (
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    OPERATIONAL_HISTORY_TABLES,
    SupportStore,
)
from support_backend.filters import classify_message
from support_backend.schema import SCHEMA_VERSION

if __package__:
    from tests._multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _PNG_BYTES,
        _create_v9_sqlite,
        _image_payload,
        _text_payload,
    )
else:
    from _multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _PNG_BYTES,
        _create_v9_sqlite,
        _image_payload,
        _text_payload,
    )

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

if __name__ == "__main__":
    from test_multimodal_store_pipeline_sticker_and_link_routing import StickerAndLinkRoutingTests as _StickerAndLinkRoutingTests
    from test_multimodal_store_pipeline_image_routing_and_attachment import ImageSchemeAAndRetentionTests as _ImageSchemeAAndRetentionTests
    from test_multimodal_store_pipeline_continuity_and_retention import ImageSchemeAAndRetentionTestsContinuityAndRetention as _ImageSchemeAAndRetentionTestsContinuityAndRetention
    from test_multimodal_store_pipeline_outbound_image_and_multimodal_reply import OutboundImageAndMultimodalReplyTests as _OutboundImageAndMultimodalReplyTests
    unittest.main()
