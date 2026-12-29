"""Check ZIP directory budgets before history and RAG allocate archive entries."""

from contextlib import closing, contextmanager
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from support_backend import SupportStore, dashboard_backup, dashboard_rag, dashboard_rag_archive


_SQLITE_HEADER = b"SQLite format 3\x00"
_MARKDOWN = b"# Guide\n"
_MEMBERS = (("support.sqlite", _SQLITE_HEADER), ("corpus/Guide.md", _MARKDOWN), ("corpus/", b""))
_MEMBER_COMMENT = b"member comment"
_MEMBER_EXTRA = struct.pack("<HH", 0x1234, 0)
_DIRECTORY_BYTES = sum(46 + len(name) for name, _ in _MEMBERS) + len(_MEMBER_COMMENT) + len(_MEMBER_EXTRA)


def _archive(*, zip64: bool) -> bytes:
    stream = io.BytesIO()
    with patch.object(zipfile, "ZIP_FILECOUNT_LIMIT", 1 if zip64 else 65_535):
        with zipfile.ZipFile(stream, "w") as archive:
            archive.comment = b"archive comment"
            for name, data in _MEMBERS:
                info = zipfile.ZipInfo(name)
                if name == "support.sqlite":
                    info.comment = _MEMBER_COMMENT
                    info.extra = _MEMBER_EXTRA
                archive.writestr(info, data)
    payload = stream.getvalue()
    if not zip64:
        return payload
    # Maximum legacy fields defer to the ZIP64 end record.
    altered = bytearray(payload)
    struct.pack_into("<HHII", altered, payload.rindex(b"PK\x05\x06") + 8, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
    return bytes(altered)


def _with_declared_count(payload: bytes, count: int, *, zip64: bool) -> bytes:
    altered = bytearray(payload)
    if zip64:
        struct.pack_into("<QQ", altered, payload.rindex(b"PK\x06\x06") + 24, count, count)
    else:
        struct.pack_into("<HH", altered, payload.rindex(b"PK\x05\x06") + 8, count, count)
    return bytes(altered)


def _with_truncated_member_comment(payload: bytes) -> bytes:
    altered = bytearray(payload)
    struct.pack_into("<H", altered, payload.rindex(b"PK\x01\x02") + 32, 1)
    return bytes(altered)


@contextmanager
def _directory_limits(*, directory_bytes: int, entries: int):
    with (
        patch.multiple(
            dashboard_backup,
            _MAX_BACKUP_ZIP_DIRECTORY_BYTES=directory_bytes,
            _MAX_BACKUP_ZIP_ENTRIES=entries,
        ),
        patch.multiple(
            dashboard_rag_archive,
            _MAX_ZIP_IMPORT_DIRECTORY_BYTES=directory_bytes,
            _MAX_ZIP_IMPORT_ENTRIES=entries,
        ),
    ):
        yield


class ZipImportPreflightTests(unittest.TestCase):
    def test_accepts_zip_at_both_limits_with_metadata_and_prefix(self) -> None:
        for zip64 in (False, True):
            with (
                self.subTest(zip64=zip64),
                _directory_limits(directory_bytes=_DIRECTORY_BYTES, entries=len(_MEMBERS)),
                tempfile.TemporaryDirectory() as directory,
            ):
                payload = b"preamble\n" + _archive(zip64=zip64)
                sqlite_path, relay, media = dashboard_backup.extract_backup_upload("bundle.zip", payload, Path(directory))
                self.assertEqual(sqlite_path.read_bytes(), _SQLITE_HEADER)
                self.assertIsNone(relay)
                self.assertEqual(media, {})

                entries, _, rejected = dashboard_rag.unpack_asset_upload_entries([("bundle.zip", payload)])
                self.assertFalse(rejected)
                self.assertEqual(entries, [("corpus", "Guide.md", _MARKDOWN)])

    def test_rejects_over_budget_or_malformed_directory_before_open(self) -> None:
        count = len(_MEMBERS)
        for zip64 in (False, True):
            archive = _archive(zip64=zip64)
            underreported = _with_declared_count(archive, 1, zip64=zip64)
            truncated = _with_truncated_member_comment(archive)
            cases = (
                ("byte limit", archive, _DIRECTORY_BYTES - 1, count, "backup_too_large"),
                ("entry limit", archive, _DIRECTORY_BYTES, count - 1, "backup_too_large"),
                ("actual entry limit", underreported, _DIRECTORY_BYTES, count - 1, "backup_too_large"),
                ("count mismatch", underreported, _DIRECTORY_BYTES, count, "invalid_zip_archive"),
                ("record boundary", truncated, _DIRECTORY_BYTES, count, "invalid_zip_archive"),
            )
            for case, payload, max_bytes, max_entries, error in cases:
                with (
                    self.subTest(zip64=zip64, case=case),
                    _directory_limits(directory_bytes=max_bytes, entries=max_entries),
                    tempfile.TemporaryDirectory() as directory,
                    patch.object(zipfile, "ZipFile", side_effect=AssertionError("ZipFile allocated")) as constructor,
                ):
                    root = Path(directory)
                    with self.assertRaisesRegex(ValueError, f"^{error}$"):
                        dashboard_backup.extract_backup_upload("bundle.zip", payload, root)
                    self.assertEqual(list(root.iterdir()), [])

                    entries, errors, rejected = dashboard_rag.unpack_asset_upload_entries([("bundle.zip", payload)])
                    self.assertTrue(rejected)
                    self.assertTrue(errors)
                    self.assertEqual(entries, [])
                    constructor.assert_not_called()

    def test_history_export_enforces_restore_entry_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with closing(SupportStore(root / "history.sqlite")) as store:
                media_store = store.media_store
                assert media_store is not None
                png = b"\x89PNG\r\n\x1a\n" + b"test"
                media = media_store.save_bytes(png)
                store.create_outbound_image_attachment(
                    account_id="library",
                    reader_id="reader",
                    mime_type=media.mime_type,
                    byte_size=media.byte_size,
                    storage_name=media.storage_name,
                    sha256=media.sha256,
                )
                with (
                    patch.object(dashboard_backup, "_MAX_BACKUP_ZIP_ENTRIES", 2),
                    self.assertRaisesRegex(ValueError, "^backup_too_large$"),
                ):
                    dashboard_backup.build_history_backup_zip(
                        store, relay_store=None, operator="admin", now_epoch=0, include_media=True,
                    )
                with patch.object(dashboard_backup, "_MAX_BACKUP_ZIP_ENTRIES", 3):
                    payload, _, _, _, _ = dashboard_backup.build_history_backup_zip(
                        store, relay_store=None, operator="admin", now_epoch=0, include_media=True,
                    )
                    _, _, restored = dashboard_backup.extract_backup_upload("bundle.zip", payload, root)
                    self.assertEqual(restored, {media.storage_name: png})
