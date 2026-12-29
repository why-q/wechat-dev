from __future__ import annotations

import io
import json
import os
import stat
import unittest
from urllib.parse import urlencode
import zipfile

if __package__:
    from tests._multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _JPG_BYTES,
        _PNG_BYTES,
        _SVG_BYTES,
        _multipart_body,
    )
else:
    from _multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _JPG_BYTES,
        _PNG_BYTES,
        _SVG_BYTES,
        _multipart_body,
    )

class MediaBackupRestoreRouteTests(_BaseMultimodalRouteTestCase):
    def test_optional_media_backup_restore_roundtrip_and_security_validation(self) -> None:
        self._seed_reader_case_and_event("o_backup_reader")
        stored = self.store.media_store.save_bytes(_PNG_BYTES)
        self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_backup_reader",
            mime_type=stored.mime_type,
            byte_size=stored.byte_size,
            storage_name=stored.storage_name,
            sha256=stored.sha256,
            fetch_status="ready",
        )

        # 1) Admin page shows optional include_media checkbox
        admin_page = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('name="include_media"', admin_page.text)

        # 2) Default backup (empty POST) omits media/
        default_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._headers(
                "admin",
                "admin-test-password",
                same_origin=True,
                content_type="application/x-www-form-urlencoded",
            ),
        )
        self.assertEqual(default_resp.status_code, 200)
        db_only_zip = default_resp.content
        with zipfile.ZipFile(io.BytesIO(db_only_zip), "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"support.sqlite", "backup-manifest.json", "relay-events.jsonl"})
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertFalse(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 0)
            self.assertEqual(manifest["media_total_bytes"], 0)

        # 3) Backup with include_media=yes bundles media/<storage_name> using ZIP_STORED
        media_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_media": "yes"}).encode("utf-8"),
            headers=self._headers(
                "admin",
                "admin-test-password",
                same_origin=True,
                content_type="application/x-www-form-urlencoded",
            ),
        )
        self.assertEqual(media_resp.status_code, 200)
        with_media_zip = media_resp.content
        media_member = f"media/{stored.storage_name}"
        with zipfile.ZipFile(io.BytesIO(with_media_zip), "r") as zf:
            self.assertIn(media_member, zf.namelist())
            info = zf.getinfo(media_member)
            self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zf.read(media_member), _PNG_BYTES)
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertTrue(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 1)
            self.assertEqual(manifest["media_total_bytes"], len(_PNG_BYTES))

        # 4) Clear operational history -> removes media from disk
        self.store.clear_operational_history()
        self.assertEqual(self.store.media_store.list_existing_files(), [])
        self.assertEqual(self.store.list_retained_media_storage_names(), [])

        # 5) Restore from media-inclusive ZIP -> restores DB + disk media file with 0600 mode
        body_ok, ctype_ok = _multipart_body(
            {"confirm": "yes"},
            files=[("backup_file", "backup-with-media.zip", with_media_zip, "application/zip")],
        )
        r_ok = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body_ok,
            headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ctype_ok),
        )
        self.assertEqual(r_ok.status_code, 303)
        loc = r_ok.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn("media=1", loc)
        self.assertEqual(self.store.media_store.read_bytes(stored.storage_name), _PNG_BYTES)
        file_mode = stat.S_IMODE(os.stat(self.store.media_store.root_dir / stored.storage_name).st_mode)
        self.assertEqual(file_mode, 0o600)

        after_page = self.client.request("GET", loc, headers=self._headers("admin", "admin-test-password"))
        self.assertIn("本地图片 1 张", after_page.text)
        restore_logs = self.store.query_system_logs(q="导入备份恢复历史数据")["items"]
        self.assertTrue(any(item.event == "history.restored" and item.detail.get("media_restored") == 1 for item in restore_logs))

        # 6) Malicious ZIPs with path traversal / nested subdir / non-image / ext mismatch / symlink are rejected cleanly
        with zipfile.ZipFile(io.BytesIO(db_only_zip), "r") as zf:
            raw_sqlite = zf.read("support.sqlite")

        def _make_evil_zip(extra_member: str, extra_bytes: bytes, *, symlink: bool = False) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as ezf:
                ezf.writestr("support.sqlite", raw_sqlite)
                if symlink:
                    zi = zipfile.ZipInfo(extra_member)
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    ezf.writestr(zi, extra_bytes)
                else:
                    ezf.writestr(extra_member, extra_bytes)
            return buf.getvalue()

        evil_cases = [
            ("media/../escape.png", _PNG_BYTES, False),
            ("media/nested/" + "a" * 32 + ".png", _PNG_BYTES, False),
            ("media/" + "a" * 32 + ".png", _SVG_BYTES, False),
            ("media/" + "b" * 32 + ".png", _JPG_BYTES, False),
            ("media/" + "c" * 32 + ".png", b"/etc/passwd", True),
        ]
        for member, data, is_sym in evil_cases:
            ezip = _make_evil_zip(member, data, symlink=is_sym)
            ebody, ectype = _multipart_body(
                {"confirm": "yes"},
                files=[("backup_file", "evil.zip", ezip, "application/zip")],
            )
            er = self.client.request(
                "POST",
                "/dashboard/admin/history/restore",
                body=ebody,
                headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ectype),
            )
            self.assertEqual(er.status_code, 303, f"expected 303 reject for {member}")
            self.assertIn("result=history-restore-corrupt", er.headers["location"], f"failed reject for {member}")
            # Existing restored media remains untouched
            self.assertEqual(self.store.media_store.read_bytes(stored.storage_name), _PNG_BYTES)

        # 7) Restoring DB-only ZIP clears stale pre-restore media files from disk
        body_db, ctype_db = _multipart_body(
            {"confirm": "yes"},
            files=[("backup_file", "db-only.zip", db_only_zip, "application/zip")],
        )
        r_db = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body_db,
            headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ctype_db),
        )
        self.assertEqual(r_db.status_code, 303)
        self.assertIn("result=history-restored", r_db.headers["location"])
        self.assertNotIn("media=", r_db.headers["location"])
        self.assertEqual(self.store.media_store.list_existing_files(), [])
        self.assertEqual(self.store.list_retained_media_storage_names(), [])

if __name__ == "__main__":
    unittest.main()
