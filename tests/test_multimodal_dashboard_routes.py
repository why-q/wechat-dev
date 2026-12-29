"""Tests for multimodal dashboard routes: media serving, multimodal replies, media backup/restore, and client JS."""

from __future__ import annotations

import unittest
from support_backend.auth import PERM_CLOSE_CASE

if __package__:
    from tests._multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _PNG_BYTES,
        _SVG_BYTES,
        _WEBP_BYTES,
    )
else:
    from _multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _PNG_BYTES,
        _SVG_BYTES,
        _WEBP_BYTES,
    )

class MediaServingRouteTests(_BaseMultimodalRouteTestCase):
    def test_media_endpoint_auth_cross_site_validation_and_serving(self) -> None:
        case_id, _ = self._seed_reader_case_and_event()
        stored_png = self.store.media_store.save_bytes(_PNG_BYTES)
        att_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            case_id=case_id,
            mime_type=stored_png.mime_type,
            byte_size=stored_png.byte_size,
            storage_name=stored_png.storage_name,
            sha256=stored_png.sha256,
            fetch_status="ready",
        )
        stored_webp = self.store.media_store.save_bytes(_WEBP_BYTES)
        webp_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type=stored_webp.mime_type,
            byte_size=stored_webp.byte_size,
            storage_name=stored_webp.storage_name,
            sha256=stored_webp.sha256,
            fetch_status="ready",
        )
        pending_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/png",
            byte_size=len(_PNG_BYTES),
            storage_name=stored_png.storage_name,
            sha256=stored_png.sha256,
            fetch_status="pending",
        )
        svg_meta_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/svg+xml",
            byte_size=len(_SVG_BYTES),
            storage_name=stored_png.storage_name,
            sha256="c" * 64,
            fetch_status="ready",
        )
        # Tampered disk file: DB claims image/png, disk holds SVG markup
        tampered_name = "d" * 32 + ".png"
        (self.store.media_store.root_dir / tampered_name).write_bytes(_SVG_BYTES)
        tampered_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/png",
            byte_size=len(_SVG_BYTES),
            storage_name=tampered_name,
            sha256="e" * 64,
            fetch_status="ready",
        )

        # 1) Unauthenticated -> 401 (non-HTML) or 303 login redirect (HTML)
        unauth_raw = self.client.request("GET", f"/dashboard/media/{att_id}")
        self.assertEqual(unauth_raw.status_code, 401)
        unauth_html = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers={"accept": "text/html,application/xhtml+xml"},
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertIn("/dashboard/login", unauth_html.headers["location"])

        # 2) User without PERM_VIEW_WORKBENCH -> 403
        self.store.create_dashboard_user(
            username="no_view_lib",
            password="pass-no-view-123",
            role="librarian",
            permissions=[PERM_CLOSE_CASE],
        )
        no_perm = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers=self._headers("no_view_lib", "pass-no-view-123"),
        )
        self.assertEqual(no_perm.status_code, 403)

        # 3) Cross-site request -> 403
        cross = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers={**self._headers(), "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(cross.status_code, 403)

        # 4) Missing, out-of-range, pending, SVG MIME, and tampered SVG disk bytes -> 404
        for bad_path in (
            "/dashboard/media/0",
            "/dashboard/media/999999",
            f"/dashboard/media/{pending_id}",
            f"/dashboard/media/{svg_meta_id}",
            f"/dashboard/media/{tampered_id}",
        ):
            r = self.client.request("GET", bad_path, headers=self._headers())
            self.assertEqual(r.status_code, 404, f"expected 404 for {bad_path}")

        # 5) Authenticated librarian gets exact PNG bytes + private & nosniff headers
        ok_lib = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._headers())
        self.assertEqual(ok_lib.status_code, 200)
        self.assertEqual(ok_lib.content, _PNG_BYTES)
        self.assertEqual(ok_lib.headers["content-type"], "image/png")
        self.assertEqual(ok_lib.headers["x-content-type-options"], "nosniff")
        self.assertEqual(ok_lib.headers["cache-control"], "private, no-store")
        self.assertEqual(ok_lib.headers["content-disposition"], "inline")

        # 6) Authenticated admin also allowed, WebP inbound raster served cleanly
        ok_admin = self.client.request(
            "GET",
            f"/dashboard/media/{webp_id}",
            headers=self._headers("admin", "admin-test-password"),
        )
        self.assertEqual(ok_admin.status_code, 200)
        self.assertEqual(ok_admin.content, _WEBP_BYTES)
        self.assertEqual(ok_admin.headers["content-type"], "image/webp")

if __name__ == "__main__":
    from test_multimodal_dashboard_routes_multimodal_reply_route import MultimodalReplyRouteTests as _MultimodalReplyRouteTests
    from test_multimodal_dashboard_routes_multipart_upload_parser import MultipartUploadParserTests as _MultipartUploadParserTests
    from test_multimodal_dashboard_routes_media_backup_restore_route import MediaBackupRestoreRouteTests as _MediaBackupRestoreRouteTests
    from test_multimodal_dashboard_routes_librarian_multimodal_script import LibrarianMultimodalScriptTests as _LibrarianMultimodalScriptTests
    unittest.main()
