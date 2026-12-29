from __future__ import annotations

from contextlib import closing
import csv
import io
import json
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import quote, unquote, urlencode
import zipfile
from support_backend import dashboard as dashboard_module
from support_backend import dashboard_backup
from support_backend.auth import PERM_CLOSE_CASE, PERM_VIEW_WORKBENCH
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE
from support_backend.filters import FilterDecision
from tests.test_dashboard import _basic_auth

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceRouteTestsSupport,
    )

class HistoryMaintenanceRouteTestsRestoreAndExports(_HistoryMaintenanceRouteTestsSupport):
    def test_admin_restore_from_backup_zip_and_sqlite_rbac_csrf_and_validation(self) -> None:
        before_counts = self.store.history_table_counts()
        content = "第一行\u2028第二行\u2029第三行\u0085结束"
        self.relay_store.clear_all()
        self.relay_store.record_event({"msg_id": "relay-2", "content": content}, client_ip="127.0.0.1")
        # 1) Create a real backup ZIP via the backup endpoint
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip = backup_resp.content

        body_ok, ctype_ok = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "wechat-support-backup.zip", backup_zip),
        )

        # Librarian forbidden (403)
        lib_headers = self._librarian_headers(same_origin=True)
        lib_headers["content-type"] = ctype_ok
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=lib_headers).status_code,
            403,
        )

        # Cross-origin forbidden (403)
        bad_origin = self._admin_headers(same_origin=True)
        bad_origin["origin"] = "https://evil.example"
        bad_origin["content-type"] = ctype_ok
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=bad_origin).status_code,
            403,
        )

        # Missing confirm checkbox rejected
        body_no_chk, ctype_no_chk = self._multipart_body(
            {},
            ("backup_file", "wechat-support-backup.zip", backup_zip),
        )
        h_no_chk = self._admin_headers(same_origin=True)
        h_no_chk["content-type"] = ctype_no_chk
        r_no_chk = self.client.request("POST", "/dashboard/admin/history/restore", body=body_no_chk, headers=h_no_chk)
        self.assertEqual(r_no_chk.status_code, 303)
        self.assertIn("result=history-restore-invalid", r_no_chk.headers["location"])

        # Corrupt ZIP / path traversal ZIP rejected cleanly without touching DB
        bad_zip_buf = io.BytesIO()
        with zipfile.ZipFile(bad_zip_buf, "w") as zf:
            zf.writestr("../escape.sqlite", b"SQLite format 3\x00bad")
        body_trav, ctype_trav = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "evil.zip", bad_zip_buf.getvalue()),
        )
        h_trav = self._admin_headers(same_origin=True)
        h_trav["content-type"] = ctype_trav
        r_trav = self.client.request("POST", "/dashboard/admin/history/restore", body=body_trav, headers=h_trav)
        self.assertEqual(r_trav.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_trav.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

        # Clear all operational history & relay log first
        self.store.clear_operational_history()
        self.relay_store.clear_all()
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.recent_events(), [])

        # 2) Restore from the exported ZIP -> full operational history + relay log recovered!
        h_ok = self._admin_headers(same_origin=True)
        h_ok["content-type"] = ctype_ok
        r_ok = self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=h_ok)
        self.assertEqual(r_ok.status_code, 303)
        loc = r_ok.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn("relay=1", loc)
        self.assertEqual(self.store.history_table_counts(), before_counts)
        self.assertEqual([event["content"] for event in self.relay_store.recent_events()], [content])

        page = self.client.request("GET", loc, headers=self._admin_headers())
        self.assertEqual(page.status_code, 200)
        self.assertIn("已从备份成功导入历史数据", page.text)

        restore_logs = self.store.query_system_logs(q="导入备份恢复历史数据")["items"]
        self.assertTrue(any(item.event == "history.restored" for item in restore_logs))

        # 3) Standalone .sqlite file restore also works
        with zipfile.ZipFile(io.BytesIO(backup_zip), "r") as zf:
            raw_sqlite = zf.read("support.sqlite")
        self.store.clear_operational_history()
        body_sql, ctype_sql = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "support.sqlite", raw_sqlite),
        )
        h_sql = self._admin_headers(same_origin=True)
        h_sql["content-type"] = ctype_sql
        r_sql = self.client.request("POST", "/dashboard/admin/history/restore", body=body_sql, headers=h_sql)
        self.assertEqual(r_sql.status_code, 303)
        self.assertIn("result=history-restored", r_sql.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

    def test_admin_restore_quoted_boundary_rfc2231_filename_and_truncated_multipart_rejected(
        self,
    ) -> None:
        before_counts = self.store.history_table_counts()
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip = backup_resp.content

        boundary = "---Backup;Quoted=Boundary88"
        rfc2231_zip_name = quote("历史备份 2026.zip", safe="")
        quoted_body = (
            f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="confirm"\r\n\r\n'
            + b"yes\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + f"Content-Disposition: form-data; name=\"backup_file\"; filename*=UTF-8''{rfc2231_zip_name}\r\n".encode("ascii")
            + b"Content-Type: application/zip\r\n\r\n"
            + backup_zip
            + b"\r\n"
            + f"--{boundary}--\r\n".encode("ascii")
        )
        quoted_ct = f'multipart/form-data; boundary="{boundary}"'

        self.store.clear_operational_history()
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

        h_ok = self._admin_headers(same_origin=True)
        h_ok["content-type"] = quoted_ct
        r_ok = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=quoted_body,
            headers=h_ok,
        )
        self.assertEqual(r_ok.status_code, 303)
        self.assertIn("result=history-restored", r_ok.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

        # Truncated multipart upload (missing closing --boundary--) rejected with 400 without mutating DB
        truncated_body = quoted_body.rsplit(f"\r\n--{boundary}--".encode("ascii"), 1)[0] + b"\r\n"
        r_trunc = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=truncated_body,
            headers=h_ok,
        )
        self.assertEqual(r_trunc.status_code, 400)
        self.assertEqual(self.store.history_table_counts(), before_counts)

    def test_backup_rejects_relay_log_exceeding_uncompressed_import_limit(self) -> None:
        with patch.object(dashboard_backup, "MAX_BACKUP_RELAY_BYTES", 1):
            response = self.client.request(
                "POST", "/dashboard/admin/history/backup", headers=self._admin_headers(same_origin=True)
            )
        self.assertEqual(response.status_code, 413)
        self.assertNotIn("content-disposition", response.headers)

    def test_media_backup_counts_missing_files_and_never_bundles_a_new_generation(self) -> None:
        media = self.store.media_store
        assert media is not None
        # The seeded attachment has a ready row but no file on disk.
        (storage_name,) = self.store.list_retained_media_storage_names()
        write = zipfile.ZipFile.write

        def clear_after_snapshot(archive, *args, **kwargs):
            write(archive, *args, **kwargs)
            self.store.clear_operational_history()
            media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"N" * 32, storage_name=storage_name)

        for mode in ("missing", "cleared"):
            with self.subTest(mode=mode), patch.object(
                zipfile.ZipFile, "write", clear_after_snapshot if mode == "cleared" else write,
            ):
                response = self.client.request(
                    "POST", "/dashboard/admin/history/backup", body=b"include_media=yes",
                    headers=self._admin_headers(same_origin=True),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-backup-media-truncated"], "1")
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    self.assertNotIn(f"media/{storage_name}", archive.namelist())
                    manifest = json.loads(archive.read("backup-manifest.json"))
                    self.assertEqual(manifest["history_table_counts"]["media_attachments"], 1)
                    self.assertEqual(manifest["media_omitted_count"], 1)

    def test_backup_with_media_enforces_restore_upload_ceiling_and_roundtrips(self) -> None:
        assert self.store.media_store is not None
        self.assertLessEqual(
            dashboard_backup._MAX_BACKUP_MEDIA_TOTAL_BYTES,
            dashboard_backup.MAX_BACKUP_UPLOAD_BYTES,
        )

        case = self.store.create_staff_case(
            account_id="official-acct", reader_id="openid-media-cap", summary="图片转派测试"
        )
        for department in ("circulation", "technology"):
            self.store.create_dashboard_user(
                username=department, password="media-test-password", department=department,
                permissions=[PERM_VIEW_WORKBENCH],
            )

        # Save three distinct ~24 KiB PNG files and register ready attachment rows
        att_ids: list[tuple[int, str, bytes]] = []
        for idx in range(3):
            raw_png = b"\x89PNG\r\n\x1a\n" + bytes([65 + idx]) * (24 * 1024 - 8)
            stored = self.store.media_store.save_bytes(raw_png)
            att_id = self.store.create_outbound_image_attachment(
                account_id="official-acct",
                reader_id="openid-media-cap",
                case_id=case.case_id,
                mime_type=stored.mime_type,
                byte_size=stored.byte_size,
                storage_name=stored.storage_name,
                sha256=stored.sha256,
                fetch_status="ready",
            )
            att_ids.append((att_id, stored.storage_name, raw_png))

        self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="technology", actor="circulation"
        )

        # Tight upload ceiling where 2 images + SQLite + relay fit, but all 3 (~72 KiB) exceed the cap
        tight_limit = 80 * 1024
        with patch.object(dashboard_backup, "MAX_BACKUP_UPLOAD_BYTES", tight_limit):
            backup_resp = self.client.request(
                "POST",
                "/dashboard/admin/history/backup",
                body=urlencode({"include_media": "yes"}).encode("utf-8"),
                headers=self._admin_headers(same_origin=True),
            )
            self.assertEqual(backup_resp.status_code, 200)
            zip_bytes = backup_resp.content
            self.assertLessEqual(
                len(zip_bytes),
                tight_limit - dashboard_backup._BACKUP_MULTIPART_HEADROOM_BYTES,
            )

            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
                bundled_media = {
                    name.split("/", 1)[1]
                    for name in zf.namelist()
                    if name.startswith("media/")
                }

            self.assertTrue(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], len(bundled_media))
            self.assertGreaterEqual(manifest["media_file_count"], 1)
            self.assertLess(manifest["media_file_count"], 3)
            self.assertTrue(manifest["media_truncated"])
            # One seeded file is missing, in addition to the files over budget.
            self.assertEqual(manifest["media_omitted_count"], 1 + len(att_ids) - len(bundled_media))
            self.assertEqual(
                backup_resp.headers["x-backup-media-truncated"],
                str(manifest["media_omitted_count"]),
            )

            # Clear state, then verify the exported ZIP round-trips through restore under the exact same limit
            self.store.clear_operational_history()
            body, ctype = self._multipart_body(
                {"confirm": "yes"},
                ("backup_file", "partial-media-backup.zip", zip_bytes),
            )
            self.assertLessEqual(len(body), tight_limit)
            h_restore = self._admin_headers(same_origin=True)
            h_restore["content-type"] = ctype
            restore_resp = self.client.request(
                "POST",
                "/dashboard/admin/history/restore",
                body=body,
                headers=h_restore,
            )

        self.assertEqual(restore_resp.status_code, 303)
        loc = restore_resp.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn(f"media={len(bundled_media)}", loc)

        # Included images stay ready and serve HTTP 200; omitted images transition cleanly to expired
        for att_id, storage_name, raw_png in att_ids:
            att = self.store.get_media_attachment(att_id)
            assert att is not None
            media_resp = self.client.request(
                "GET",
                f"/dashboard/media/{att_id}",
                headers={"authorization": _basic_auth("technology", "media-test-password")},
            )
            if storage_name in bundled_media:
                previous_owner = self.client.request(
                    "GET",
                    f"/dashboard/media/{att_id}",
                    headers={"authorization": _basic_auth("circulation", "media-test-password")},
                )
                self.assertEqual(previous_owner.status_code, 404)
                self.assertEqual(att["fetch_status"], "ready")
                self.assertEqual(att["storage_name"], storage_name)
                self.assertEqual(media_resp.status_code, 200)
                self.assertEqual(media_resp.content, raw_png)
            else:
                self.assertEqual(att["fetch_status"], "expired")
                self.assertEqual(att["storage_name"], "")
                self.assertEqual(att["fetch_error"], "not_in_backup")
                self.assertEqual(media_resp.status_code, 404)

    def test_restore_db_only_backup_reconciles_ready_media_to_unavailable_placeholder(self) -> None:
        assert self.store.media_store is not None
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        stored = self.store.media_store.save_bytes(png_bytes)
        inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-dbonly-img",
                "msg_type": "image",
                "msg_id": "msg-img-dbonly-1",
                "content": "[图片消息]",
                "media_id": "wx-media-dbonly-1",
            },
            FilterDecision(category="question", reason="normal", normalized_text=""),
        )
        assert inb.pending_media_attachment_id is not None
        att_id = inb.pending_media_attachment_id
        self.store.update_media_attachment_fetched(
            att_id,
            status="ready",
            mime_type=stored.mime_type,
            byte_size=stored.byte_size,
            storage_name=stored.storage_name,
            sha256=stored.sha256,
        )

        # Before backup/restore: media serves 200 and history reports ready
        pre_media = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._librarian_headers())
        self.assertEqual(pre_media.status_code, 200)
        pre_hist = self.client.request(
            "GET",
            f"/dashboard/librarian/inbox/{inb.seq}/history",
            headers=self._librarian_headers(),
        )
        self.assertEqual(pre_hist.status_code, 200)
        pre_items = json.loads(pre_hist.text)["items"]
        self.assertTrue(any(it.get("attachment", {}).get("fetch_status") == "ready" for it in pre_items))

        # Default DB-only backup omits media files
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        self.assertEqual(backup_resp.headers["x-backup-media-truncated"], "0")

        # Restore default DB-only backup -> wipes disk media and reconciles ready rows to expired
        body, ctype = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "db-only-backup.zip", backup_resp.content),
        )
        h_restore = self._admin_headers(same_origin=True)
        h_restore["content-type"] = ctype
        restore_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body,
            headers=h_restore,
        )
        self.assertEqual(restore_resp.status_code, 303)
        self.assertIn("result=history-restored", restore_resp.headers["location"])
        self.assertEqual(self.store.media_store.list_existing_files(), [])

        # Restored attachment row must no longer be 'ready'
        att_after = self.store.get_media_attachment(att_id)
        assert att_after is not None
        self.assertEqual(att_after["fetch_status"], "expired")
        self.assertEqual(att_after["storage_name"], "")
        self.assertEqual(att_after["fetch_error"], "not_in_backup")

        # Media endpoint returns 404, history JSON reports 'expired', and workbench renders unavailable placeholder (no broken img)
        post_media = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._librarian_headers())
        self.assertEqual(post_media.status_code, 404)
        post_hist = self.client.request(
            "GET",
            f"/dashboard/librarian/inbox/{inb.seq}/history",
            headers=self._librarian_headers(),
        )
        self.assertEqual(post_hist.status_code, 200)
        post_items = json.loads(post_hist.text)["items"]
        self.assertTrue(any(it.get("attachment", {}).get("fetch_status") == "expired" for it in post_items))

        workbench = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox",
            headers=self._librarian_headers(),
        )
        self.assertEqual(workbench.status_code, 200)
        self.assertNotIn(f'src="/dashboard/media/{att_id}"', workbench.text)
        self.assertIn("图片暂不可查看", workbench.text)

    def test_admin_restore_route_neutralizes_pending_backup_attachments_and_syncs_atomically(self) -> None:
        assert self.store.media_store is not None
        pending_inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-route-pending",
                "msg_type": "image",
                "msg_id": "msg-route-pending-1",
                "media_id": "wx-route-pending-1",
            },
            FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
        )
        assert pending_inb.pending_media_attachment_id is not None
        pending_id = pending_inb.pending_media_attachment_id

        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)

        body, ctype = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "pending-backup.zip", backup_resp.content),
        )
        h_restore = self._admin_headers(same_origin=True)
        h_restore["content-type"] = ctype
        restore_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body,
            headers=h_restore,
        )
        self.assertEqual(restore_resp.status_code, 303)
        self.assertIn("result=history-restored", restore_resp.headers["location"])

        att = self.store.get_media_attachment(pending_id)
        assert att is not None
        self.assertEqual(att["fetch_status"], "expired")
        self.assertEqual(att["storage_name"], "")
        self.assertEqual(att["fetch_error"], "not_in_backup")

    def test_feedback_export_markdown_and_csv_sanitized_full_count_and_rbac(self) -> None:
        # Seed 24 additional feedbacks (total 25 > 20 dashboard display cap) including formula payload
        for idx in range(24):
            text = "=CMD|'/C calc'!A0" if idx == 0 else f"第 {idx + 1} 条馆舍建议"
            self.store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": f"openid-hidden-fb-{idx}",
                    "msg_type": "text",
                    "msg_id": f"msg-fb-extra-{idx}",
                    "content": text,
                },
                FilterDecision(category="feedback", reason="suggestion", normalized_text=text),
            )

        # User without view_workbench permission is rejected (403)
        self.store.create_dashboard_user(
            username="no_wb_user",
            password="pass-no-wb-123",
            role="librarian",
            permissions=[PERM_CLOSE_CASE],
        )
        no_wb_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={"authorization": _basic_auth("no_wb_user", "pass-no-wb-123")},
        )
        self.assertEqual(no_wb_resp.status_code, 403)

        # Cross-site fetch rejected
        cross = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={**self._librarian_headers(), "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(cross.status_code, 403)

        # Invalid format rejected
        bad_fmt = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=docx",
            headers=self._librarian_headers(),
        )
        self.assertEqual(bad_fmt.status_code, 400)

        # Markdown export by librarian returns all 25 feedbacks, zero OpenIDs
        md_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers=self._librarian_headers(),
        )
        self.assertEqual(md_resp.status_code, 200)
        self.assertIn("text/markdown", md_resp.headers["content-type"])
        self.assertEqual(md_resp.headers["cache-control"], "no-store")
        self.assertEqual(md_resp.headers["x-export-count"], "25")
        self.assertIn('attachment; filename="library-feedback-', md_resp.headers["content-disposition"])
        self.assertIn("# 图书馆智能客服 · 读者意见反馈文档", md_resp.text)
        self.assertIn("> 建议增加东海岸馆自习区插座", md_resp.text)
        self.assertIn("> 另外空调温度偏低", md_resp.text)
        self.assertIn("第 24 条馆舍建议", md_resp.text)
        self.assertNotIn("openid-secret-reader", md_resp.text)
        self.assertNotIn("openid-hidden-fb", md_resp.text)
        self.assertNotIn("official-acct", md_resp.text)

        # CSV export includes UTF-8 BOM, sanitizes spreadsheet formulas, zero OpenIDs
        csv_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=csv",
            headers=self._admin_headers(),
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.headers["content-type"])
        self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
        csv_text = csv_resp.content.decode("utf-8-sig")
        self.assertIn("反馈编号,提交时间(UTC+8),状态,反馈内容,馆员备注", csv_text)
        self.assertIn("'=CMD|'/C calc'!A0", csv_text)
        self.assertNotIn("openid-hidden-fb", csv_text)

        # Librarian workbench renders feedback export links and full total chip
        lib_page = self.client.request("GET", "/dashboard/librarian", headers=self._librarian_headers())
        self.assertEqual(lib_page.status_code, 200)
        self.assertIn("/dashboard/feedback/export?format=md", lib_page.text)
        self.assertIn("/dashboard/feedback/export?format=csv", lib_page.text)
        self.assertIn(f"每次最多导出最新 {dashboard_module.DEFAULT_FEEDBACK_EXPORT_LIMIT} 条", lib_page.text)
        self.assertIn("反馈正文和馆员备注可能含个人信息，分享前请人工核对", lib_page.text)
        self.assertIn("只省略单独存储的读者标识和账号标识", lib_page.text)
        self.assertIn("近期 20 / 共 25 条", lib_page.text)

        export_logs = self.store.query_system_logs(q="意见反馈文档")["items"]
        self.assertTrue(any(item.event == "feedback.exported" for item in export_logs))

    def test_feedback_export_distinguishes_exact_limit_from_truncation(self) -> None:
        content = "合成反馈：请联系 TEST-READER\n此处保留换行"
        note = "合成馆员备注，包含 TEST-NOTE"
        with closing(sqlite3.connect(self.root / "support.sqlite")) as conn, conn:
            conn.executemany(
                """INSERT INTO feedback_records
                    (feedback_id, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note)
                    VALUES (?, 'hidden-export-account', 'hidden-export-reader', 0, '1970-01-01', ?, ?)""",
                ((i, content, note) for i in range(2, 10_002)),
            )
            conn.execute("DELETE FROM feedback_records WHERE feedback_id = 10001")

        for total in (10_000, 10_001):
            truncated = total > 10_000
            if truncated:
                with closing(sqlite3.connect(self.root / "support.sqlite")) as conn, conn:
                    conn.execute(
                        """INSERT INTO feedback_records
                            (feedback_id, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note)
                            SELECT 10001, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note
                            FROM feedback_records WHERE feedback_id = 10000"""
                    )
            for fmt in ("csv", "md"):
                with self.subTest(total=total, fmt=fmt):
                    resp = self.client.request(
                        "GET", f"/dashboard/feedback/export?format={fmt}", headers=self._admin_headers(),
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers["x-export-count"], "10000")
                    self.assertEqual(resp.headers["x-export-truncated"], str(truncated).lower())
                    self.assertNotIn("hidden-export-", resp.text)
                    if fmt == "csv":
                        disposition = unquote(resp.headers["content-disposition"])
                        if truncated:
                            self.assertIn("-truncated-latest-10000.csv", disposition)
                            self.assertIn("filename*=UTF-8''已截断-仅最新10000条-", disposition)
                        else:
                            self.assertNotIn("truncated", disposition)
                            self.assertNotIn("已截断", disposition)
                        rows = csv.reader(io.StringIO(resp.content.decode("utf-8-sig"), newline=""))
                        self.assertEqual(next(rows), ["反馈编号", "提交时间(UTC+8)", "状态", "反馈内容", "馆员备注"])
                        newest = next(rows)
                        self.assertEqual(newest, [str(total), "1970-01-01 08:00:00", "已记录", content, note])
                        self.assertEqual([row[0] for row in rows if len(row) == 5],
                                         [str(i) for i in range(total - 1, total - 10_000, -1)])
                    else:
                        self.assertEqual(resp.text.count("\n## "), 10_000)
                        self.assertIn(f"## 1. 反馈 #{total}（", resp.text)
                        self.assertIn(f"## 10000. 反馈 #{total - 9_999}（", resp.text)
                        self.assertIn("只省略单独存储的读者标识和账号标识", resp.text)
                        self.assertIn("反馈正文和馆员备注可能含个人信息，分享前请人工核对", resp.text)
                        self.assertIn("> 合成反馈：请联系 TEST-READER\n> 此处保留换行", resp.text)
                        self.assertIn(f"- **馆员备注**：{note}", resp.text)
                        warning = (
                            "**导出已截断**：超出每次 10000 条上限，"
                            "仅导出最新 10000 条，更早的记录未导出。"
                        )
                        if truncated:
                            self.assertIn(warning, resp.text.partition("\n## ")[0])
                        else:
                            self.assertNotIn("导出已截断", resp.text)

    def test_admin_inline_script_phrase_unlock_logic_and_csp(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        # Verify CSP header embeds exact SHA-256 of _ADMIN_ALLOWLIST_SCRIPT
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertIn(f"'sha256-{dashboard_module._ADMIN_SCRIPT_SHA256}'", resp.headers["content-security-policy"])

        harness = f"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function mkInput(attrs) {{
  const listeners = {{}};
  return {{
    checked: false,
    value: '',
    disabled: true,
    textContent: '',
    classList: {{ map: {{}}, toggle(k, v) {{ this.map[k] = Boolean(v); }} }},
    getAttribute(k) {{ return attrs[k] || null; }},
    addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    fire(ev) {{ (listeners[ev] || []).forEach((fn) => fn()); }},
  }};
}}
const expected = {json.dumps(CLEAR_HISTORY_CONFIRM_PHRASE, ensure_ascii=False)};
const chk = mkInput({{}});
const phrase = mkInput({{ 'data-expected': expected }});
const submit = mkInput({{}});
const hint = mkInput({{}});
const byId = {{
  'history-clear-check': chk,
  'history-clear-phrase': phrase,
  'history-clear-submit': submit,
  'history-clear-hint': hint,
}};
global.document = {{
  getElementById(id) {{ return byId[id] || null; }},
  querySelectorAll() {{ return []; }},
}};
eval(src);
const states = [];
states.push({{ step: 'init', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = true; chk.fire('change');
states.push({{ step: 'checked_only', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '我明白此操作不可逆'; phrase.fire('input');
states.push({{ step: 'partial_phrase', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '  ' + expected + '  '; phrase.fire('input');
states.push({{ step: 'matched', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = false; chk.fire('change');
states.push({{ step: 'unchecked', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
console.log(JSON.stringify(states));
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._ADMIN_ALLOWLIST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        states = {row["step"]: row for row in json.loads(raw)}
        self.assertTrue(states["init"]["disabled"])
        self.assertTrue(states["checked_only"]["disabled"])
        self.assertTrue(states["partial_phrase"]["disabled"])
        self.assertFalse(states["matched"]["disabled"])
        self.assertTrue(states["matched"]["ready"])
        self.assertTrue(states["unchecked"]["disabled"])

if __name__ == "__main__":
    unittest.main()
