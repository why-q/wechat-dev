"""Core persistence and media validation tests for librarian-to-admin staff feedback."""

from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from support_backend import SupportStore
from support_backend.db import OPERATIONAL_HISTORY_TABLES, RESTORABLE_CONFIG_TABLES
from support_backend.media import (
    MediaValidationError,
    StaffFeedbackMediaStore,
    detect_staff_feedback_attachment,
    detect_video_mime,
    is_safe_staff_feedback_storage_name,
    sanitize_attachment_display_name,
)
from support_backend.schema import SCHEMA_VERSION

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x02\x00"
    b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
_FAKE_MOV = b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00qt  " + b"\x00" * 32
_FAKE_WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm\x42\x87\x81\x02" + b"\x00" * 32
_FAKE_MKV = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x88matroska\x42\x87\x81\x02" + b"\x00" * 32
_FAKE_HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1" + b"\x00" * 32
_FAKE_PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"


class StaffFeedbackMediaTests(unittest.TestCase):
    def test_video_and_attachment_magic_detection_and_rejections(self) -> None:
        self.assertEqual(detect_video_mime(_FAKE_MP4), ("video/mp4", ".mp4"))
        self.assertEqual(detect_video_mime(_FAKE_MOV), ("video/quicktime", ".mov"))
        self.assertEqual(detect_video_mime(_FAKE_WEBM), ("video/webm", ".webm"))
        self.assertEqual(detect_video_mime(_FAKE_MKV), ("video/x-matroska", ".mkv"))
        self.assertIsNone(detect_video_mime(_FAKE_HEIC))
        self.assertIsNone(detect_video_mime(b"not a video"))

        self.assertEqual(
            detect_staff_feedback_attachment(_PNG_1X1, "bug.png"),
            ("image", "image/png", ".png"),
        )
        self.assertEqual(
            detect_staff_feedback_attachment(_FAKE_WEBM, "screen.webm"),
            ("video", "video/webm", ".webm"),
        )
        self.assertEqual(
            detect_staff_feedback_attachment(_FAKE_PDF, "report.pdf"),
            ("file", "application/pdf", ".pdf"),
        )
        self.assertEqual(
            detect_staff_feedback_attachment(b"2026-12-09 ERROR traceback\n", "error.log"),
            ("file", "text/plain", ".log"),
        )
        self.assertEqual(
            detect_staff_feedback_attachment('{"ok":true}'.encode("utf-8"), "diag.json"),
            ("file", "application/json", ".json"),
        )

        # Reject spoofed or dangerous files
        self.assertIsNone(detect_staff_feedback_attachment(b"<svg onload=alert(1)>", "xss.svg"))
        self.assertIsNone(detect_staff_feedback_attachment(b"<!doctype html><html>", "evil.txt"))
        self.assertIsNone(detect_staff_feedback_attachment(b"MZ\x90\x00", "run.exe"))
        self.assertIsNone(detect_staff_feedback_attachment(b"abc\x00def", "bin.log"))
        self.assertIsNone(detect_staff_feedback_attachment(b"\xff\xfe\x00", "bad.txt"))

    def test_sanitize_display_name_and_storage_save_delete_and_limits(self) -> None:
        self.assertEqual(
            sanitize_attachment_display_name("C:\\Users\\lib\\..\\..\\报错截图\x00.png"),
            "报错截图.png",
        )
        self.assertEqual(
            sanitize_attachment_display_name("../../../.hidden", fallback_ext=".webm"),
            "hidden",
        )
        self.assertEqual(
            sanitize_attachment_display_name("   ", fallback_ext=".webm"),
            "attachment.webm",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "sfb-media"
            media = StaffFeedbackMediaStore(
                root,
                max_image_bytes=2048,
                max_video_bytes=4096,
                max_file_bytes=2048,
            )
            saved_vid = media.save_bytes(_FAKE_WEBM, original_filename="../录屏演示.webm")
            self.assertEqual(saved_vid.kind, "video")
            self.assertEqual(saved_vid.mime_type, "video/webm")
            self.assertEqual(saved_vid.original_filename, "录屏演示.webm")
            self.assertTrue(is_safe_staff_feedback_storage_name(saved_vid.storage_name))
            resolved = media.resolve_safe_path(saved_vid.storage_name)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual((os.stat(resolved).st_mode & 0o777), 0o600)
            self.assertEqual((os.stat(root).st_mode & 0o777), 0o700)
            self.assertTrue(media.sniff_header(resolved).startswith(b"\x1a\x45\xdf\xa3"))

            with self.assertRaises(MediaValidationError) as ctx_big:
                media.save_bytes(b"a" * 3000, original_filename="huge.txt")
            self.assertEqual(str(ctx_big.exception), "attachment_too_large")

            with self.assertRaises(MediaValidationError) as ctx_empty:
                media.save_bytes(b"", original_filename="empty.png")
            self.assertEqual(str(ctx_empty.exception), "empty_attachment")

            self.assertIsNone(media.resolve_safe_path("../etc/passwd"))
            self.assertEqual(media.delete_files([saved_vid.storage_name, "../bad"]), 1)
            self.assertIsNone(media.resolve_safe_path(saved_vid.storage_name))


class StaffFeedbackStoreTests(unittest.TestCase):
    def test_schema_v13_and_migration_from_v12(self) -> None:
        self.assertGreaterEqual(SCHEMA_VERSION, 13)
        self.assertNotIn("staff_feedback_items", OPERATIONAL_HISTORY_TABLES)
        self.assertNotIn("staff_feedback_attachments", OPERATIONAL_HISTORY_TABLES)
        self.assertNotIn("staff_feedback_items", RESTORABLE_CONFIG_TABLES)
        self.assertNotIn("staff_feedback_attachments", RESTORABLE_CONFIG_TABLES)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy-v12.db"
            with SupportStore(db_path) as initial_store:
                self.assertEqual(initial_store.overview_metrics()["schema_version"], SCHEMA_VERSION)
            conn = sqlite3.connect(db_path)
            conn.execute("DROP TABLE IF EXISTS staff_feedback_attachments")
            conn.execute("DROP TABLE IF EXISTS staff_feedback_items")
            conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', '12')")
            conn.commit()
            conn.close()

            with SupportStore(db_path) as store:
                self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)
                created = store.create_staff_feedback(
                    category="bug",
                    title="迁移后测试反馈",
                    content="迁移后应可正常写入。",
                    submitter_username="lib_a",
                )
                self.assertEqual(created["feedback_id"], 1)

    def test_crud_filters_unread_reply_poll_history_survival_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "support.db"
            clock_val = 1_765_000_000.0
            with SupportStore(db_path, clock=lambda: clock_val) as store:
                assert store.staff_feedback_media_store is not None
                stored_img = store.staff_feedback_media_store.save_bytes(
                    _PNG_1X1, original_filename="err.png"
                )
                stored_vid = store.staff_feedback_media_store.save_bytes(
                    _FAKE_MP4, original_filename="flow.mp4"
                )

                fb1 = store.create_staff_feedback(
                    category="bug",
                    title="回复按钮点击无效",
                    content="点击发送后一直转圈",
                    page_context="馆员工作台",
                    submitter_username="lib_a",
                    submitter_display_name="张馆员",
                    attachments=[
                        {
                            "kind": stored_img.kind,
                            "original_filename": stored_img.original_filename,
                            "mime_type": stored_img.mime_type,
                            "byte_size": stored_img.byte_size,
                            "storage_name": stored_img.storage_name,
                            "sha256": stored_img.sha256,
                        },
                        {
                            "kind": stored_vid.kind,
                            "original_filename": stored_vid.original_filename,
                            "mime_type": stored_vid.mime_type,
                            "byte_size": stored_vid.byte_size,
                            "storage_name": stored_vid.storage_name,
                            "sha256": stored_vid.sha256,
                        },
                    ],
                )
                clock_val += 60.0
                fb2 = store.create_staff_feedback(
                    category="permission",
                    title="申请回复读者权限",
                    content="新入职值班需要开通回复读者权限",
                    submitter_username="lib_b",
                    submitter_display_name="李馆员",
                )

                self.assertEqual(len(fb1["attachments"]), 2)
                self.assertEqual(
                    store.count_staff_feedback(),
                    {
                        "total": 2,
                        "open": 2,
                        "in_progress": 0,
                        "resolved": 0,
                        "closed": 0,
                        "active": 2,
                        "unread_reply": 0,
                    },
                )
                self.assertEqual(len(store.list_staff_feedback(category="permission")), 1)
                self.assertEqual(len(store.list_staff_feedback(submitter_username="lib_a")), 1)

                # Poll incremental notifications (excluding submitter if same operator)
                boot = store.poll_staff_feedback_notifications(after_id=None)
                self.assertEqual(boot["latest_id"], fb2["feedback_id"])
                self.assertEqual(boot["open_count"], 2)
                self.assertEqual(boot["items"], [])

                inc = store.poll_staff_feedback_notifications(
                    after_id=0, exclude_submitter="lib_b"
                )
                self.assertEqual(len(inc["items"]), 1)
                self.assertEqual(inc["items"][0]["feedback_id"], fb1["feedback_id"])
                self.assertEqual(inc["items"][0]["video_count"], 1)
                self.assertEqual(inc["items"][0]["image_count"], 1)

                # Admin replies & updates status -> sets submitter_unread_reply
                updated = store.update_staff_feedback_admin(
                    fb1["feedback_id"],
                    status="in_progress",
                    admin_reply="已复现，正在排查 Nginx 超时配置。",
                    operator_username="admin",
                    operator_display_name="系统管理员",
                )
                assert updated is not None
                self.assertTrue(updated["submitter_unread_reply"])
                self.assertEqual(
                    store.count_staff_feedback(submitter_username="lib_a")["unread_reply"],
                    1,
                )
                # Non-open item cannot be withdrawn by submitter
                self.assertEqual(
                    store.delete_staff_feedback(
                        fb1["feedback_id"], only_if_submitter="lib_a", only_if_open=True
                    ),
                    (False, []),
                )
                revisions = {fb1["feedback_id"]: store.staff_feedback_reply_revision(updated)}
                self.assertEqual(store.mark_staff_feedback_replies_seen("lib_b", revisions), 0)
                self.assertEqual(store.mark_staff_feedback_replies_seen("lib_a", revisions), 1)
                self.assertEqual(
                    store.count_staff_feedback(submitter_username="lib_a")["unread_reply"],
                    0,
                )

                # Clear operational reader history preserves staff feedback and disk files
                store.clear_operational_history()
                self.assertIsNotNone(store.get_staff_feedback(fb1["feedback_id"]))
                self.assertIsNotNone(
                    store.staff_feedback_media_store.resolve_safe_path(stored_vid.storage_name)
                )

                # Delete feedback also removes disk files
                deleted, removed_names = store.delete_staff_feedback(fb1["feedback_id"])
                self.assertTrue(deleted)
                self.assertEqual(set(removed_names), {stored_img.storage_name, stored_vid.storage_name})
                self.assertIsNone(
                    store.staff_feedback_media_store.resolve_safe_path(stored_img.storage_name)
                )
                self.assertIsNone(
                    store.staff_feedback_media_store.resolve_safe_path(stored_vid.storage_name)
                )

    def _seed_feedback_with_attachments(self, store: SupportStore) -> dict:
        media = store.staff_feedback_media_store
        assert media is not None
        return store.create_staff_feedback(
            category="bug", title="两个附件", content="反馈内容", submitter_username="lib_a",
            attachments=[
                asdict(media.save_bytes(_PNG_1X1, original_filename="err.png")),
                asdict(media.save_bytes(_FAKE_MP4, original_filename="flow.mp4")),
            ],
        )

    def _assert_live_feedback_files(self, store: SupportStore, feedback: dict) -> None:
        self.assertEqual(store.get_staff_feedback(feedback["feedback_id"]), feedback)
        media = store.staff_feedback_media_store
        assert media is not None
        for attachment, content in zip(feedback["attachments"], (_PNG_1X1, _FAKE_MP4), strict=True):
            self.assertEqual((media.root_dir / attachment["storage_name"]).read_bytes(), content)

    def test_delete_rolls_back_when_sqlite_refuses_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td, SupportStore(Path(td) / "support.db") as store:
            feedback = self._seed_feedback_with_attachments(store)

            def deny_commit(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            store._conn.set_authorizer(deny_commit)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    store.delete_staff_feedback(feedback["feedback_id"])
            finally:
                store._conn.set_authorizer(None)
            self._assert_live_feedback_files(store, feedback)
            self.assertTrue(store.delete_staff_feedback(feedback["feedback_id"])[0])

    def test_delete_process_exit_recovers_from_sqlite_commit_result(self) -> None:
        for boundary in ("before_commit", "after_commit"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "support.db"
                with SupportStore(db_path) as store:
                    feedback = self._seed_feedback_with_attachments(store)
                fid = feedback["feedback_id"]
                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
import sqlite3
import sys
from support_backend import SupportStore


def exit_before_commit(action, operation, *_):
    if action == sqlite3.SQLITE_TRANSACTION and operation == 'COMMIT':
        os._exit(76)
    return sqlite3.SQLITE_OK


def exit_after_commit(*_args, **_kwargs):
    os._exit(77)


with SupportStore(sys.argv[1]) as store:
    if sys.argv[3] == 'before_commit':
        store._conn.set_authorizer(exit_before_commit)
    else:
        store.staff_feedback_media_store.finish_staged_delete = exit_after_commit
    store.delete_staff_feedback(int(sys.argv[2]))
""", str(db_path), str(fid), boundary],
                    capture_output=True, text=True, timeout=8,
                )
                self.assertEqual(crashed.returncode, 76 if boundary == "before_commit" else 77, crashed.stderr)
                root = db_path.parent / "staff-feedback-media"
                with SupportStore(db_path) as reopened:
                    if boundary == "before_commit":
                        self._assert_live_feedback_files(reopened, feedback)
                        self.assertCountEqual(root.iterdir(), [root / a["storage_name"] for a in feedback["attachments"]])
                    else:
                        self.assertIsNone(reopened.get_staff_feedback(fid))
                        self.assertEqual(list(root.iterdir()), [])

    def test_recovery_on_another_connection_does_not_restore_an_active_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "support.db"
            with SupportStore(db_path) as store, SupportStore(db_path) as other:
                feedback = self._seed_feedback_with_attachments(store)
                other._conn.execute("PRAGMA busy_timeout = 0")
                first = feedback["attachments"][0]["storage_name"]
                rename = os.rename

                def recover_during_rename(src, dst, **kwargs):
                    rename(src, dst, **kwargs)
                    if src == first:
                        other._recover_staff_feedback_deletes()

                with mock.patch("support_backend.media.os.rename", side_effect=recover_during_rename):
                    self.assertTrue(store.delete_staff_feedback(feedback["feedback_id"])[0])
                self.assertIsNone(other.get_staff_feedback(feedback["feedback_id"]))
                self.assertEqual(list((db_path.parent / "staff-feedback-media").iterdir()), [])

    def test_committed_cleanup_retries_without_unlinking_a_new_live_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "support.db"
            with SupportStore(db_path) as store, SupportStore(db_path) as other:
                feedback = self._seed_feedback_with_attachments(store)
                fid = feedback["feedback_id"]
                blocked = feedback["attachments"][1]
                root = db_path.parent / "staff-feedback-media"
                unlink = os.unlink

                def fail_cleanup(path, *, dir_fd=None):
                    if str(path).endswith(blocked["storage_name"]):
                        raise PermissionError("cannot remove staged attachment")
                    unlink(path, dir_fd=dir_fd)

                with mock.patch("support_backend.media.os.unlink", side_effect=fail_cleanup):
                    self.assertTrue(store.delete_staff_feedback(fid)[0])
                self.assertIsNone(other.get_staff_feedback(fid))
                residual, = root.iterdir()
                self.assertEqual(residual.read_bytes(), _FAKE_MP4)
                # A database sharing this directory cannot infer that this stage committed.
                with SupportStore(db_path.with_name("other.db")):
                    self.assertEqual(residual.read_bytes(), _FAKE_MP4)
                current = root / blocked["storage_name"]
                current.write_bytes(b"new attachment")
                new_feedback = other.create_staff_feedback(
                    category="bug", title="新反馈", content="反馈内容", submitter_username="lib_b",
                    attachments=[blocked],
                )
                self.assertEqual(other.delete_staff_feedback(fid), (False, []))
                self.assertEqual(other.get_staff_feedback(new_feedback["feedback_id"]), new_feedback)
                self.assertEqual(current.read_bytes(), b"new attachment")
                self.assertEqual(list(root.iterdir()), [current])

    def test_delete_preserves_index_and_unrelated_files_for_unsafe_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td, SupportStore(Path(td) / "support.db") as store:
            media_dir = Path(td) / "staff-feedback-media"
            media_dir.mkdir()
            unrelated = Path(td) / "other.txt"
            unrelated.write_bytes(b"unrelated")
            symlink = media_dir / ("a" * 32 + ".txt")
            symlink.symlink_to(unrelated)
            directory = media_dir / ("b" * 32 + ".txt")
            directory.mkdir()
            for name in ("../other.txt", symlink.name, directory.name):
                with self.subTest(name=name):
                    feedback = store.create_staff_feedback(
                        category="bug", title="附件路径", content="反馈内容", submitter_username="lib_a",
                        attachments=[{"kind": "file", "mime_type": "text/plain", "storage_name": name}],
                    )
                    with self.assertRaises(OSError):
                        store.delete_staff_feedback(feedback["feedback_id"])
                    self.assertEqual(store.get_staff_feedback(feedback["feedback_id"]), feedback)
            self.assertEqual(unrelated.read_bytes(), b"unrelated")
            self.assertTrue(symlink.is_symlink())
            self.assertTrue(directory.is_dir())


if __name__ == "__main__":
    unittest.main()
