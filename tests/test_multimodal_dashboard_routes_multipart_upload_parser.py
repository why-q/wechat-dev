from __future__ import annotations

import asyncio
import base64
import threading
import unittest
from unittest import mock
from urllib.parse import quote
from fastapi import Request
from support_backend import dashboard as dashboard_module

class MultipartUploadParserTests(unittest.TestCase):
    @staticmethod
    def _make_request(content_type: str, body: bytes, *, chunk_size: int = 1024) -> Request:
        chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)] or [b""]
        idx = 0

        async def receive() -> dict[str, object]:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        headers = [(b"content-type", content_type.encode("latin-1"))] if content_type else []
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/upload",
            "headers": headers,
        }
        return Request(scope, receive)

    def test_read_multipart_uploads_offloads_to_thread_clears_buffer_and_preserves_binary_and_cte(
        self,
    ) -> None:
        boundary = "B;quoted=42"
        binary_payload = (
            b"\x00\x01\r\n\r\r\n\n\xff\xfe"
            + b"--" + boundary.encode("ascii") + b"_prefix\r\n"
            + b"\r\n--" + boundary.encode("ascii") + b"--suffix\r\n"
            + b"tail\r"
        )
        b64_source = b"\x89PNG\r\n\x1a\n\x00\xffbase64-binary-payload"
        b64_wrapped = base64.b64encode(b64_source)[:16] + b"\r\n" + base64.b64encode(b64_source)[16:]
        rfc2231_name = quote("中文 文件.bin", safe="")
        raw = (
            f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="note"\r\n\r\n'
            + "  说明文字  ".encode("utf-8")
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + 'Content-Disposition: form-data; name="files"; filename="原图 (1).bin"\r\n'.encode("utf-8")
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + binary_payload
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + f"Content-Disposition: form-data; name=\"files\"; filename*=UTF-8''{rfc2231_name}\r\n".encode("ascii")
            + b"Content-Transfer-Encoding: BASE64 \r\n\r\n"
            + b64_wrapped
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="qp_field"\r\n'
            + b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
            + b"hello=20world=0A\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="other"; filename="ignored.bin"\r\n\r\n'
            + b"should-skip\r\n"
            + f"--{boundary}--".encode("ascii")
        )
        ct = f'multipart/form-data; boundary="{boundary}"'

        parser_thread_ids: list[int] = []
        observed_buffers: list[bytearray] = []
        orig_parse = dashboard_module._parse_multipart_body

        def spy_parse(body: bytearray, bound: bytes, *, file_field: str | None = None):
            parser_thread_ids.append(threading.get_ident())
            observed_buffers.append(body)
            return orig_parse(body, bound, file_field=file_field)

        async def run() -> tuple[int, dict[str, str], list[tuple[str, bytes]], int]:
            loop_tid = threading.get_ident()
            req = self._make_request(ct, raw, chunk_size=128)
            with mock.patch.object(dashboard_module, "_parse_multipart_body", side_effect=spy_parse):
                fields, uploads, status = await dashboard_module._read_multipart_uploads(
                    req, max_bytes=1024 * 1024, file_field="files"
                )
            return loop_tid, fields, uploads, status

        loop_tid, fields, uploads, status = asyncio.run(run())
        self.assertEqual(status, 200)
        self.assertEqual(len(parser_thread_ids), 1)
        self.assertNotEqual(parser_thread_ids[0], loop_tid)
        # Raw buffered bytearray must be cleared immediately after slicing to prevent RAM retention
        self.assertEqual(len(observed_buffers[0]), 0)
        self.assertEqual(fields, {"note": "说明文字", "qp_field": "hello world"})
        self.assertEqual(
            uploads,
            [
                ("原图 (1).bin", binary_payload),
                ("中文 文件.bin", b64_source),
            ],
        )

        # LF-only framing and empty file input skipping also work cleanly
        lf_raw = (
            b"--LFBOUND\n"
            b'Content-Disposition: form-data; name="k"\n\n'
            b"v\n"
            b"--LFBOUND\n"
            b'Content-Disposition: form-data; name="files"; filename=""\n\n'
            b"\n"
            b"--LFBOUND--\n"
        )
        lf_fields, lf_uploads, lf_status = asyncio.run(
            dashboard_module._read_multipart_uploads(
                self._make_request("multipart/form-data; boundary=LFBOUND", lf_raw)
            )
        )
        self.assertEqual(lf_status, 200)
        self.assertEqual(lf_fields, {"k": "v"})
        self.assertEqual(lf_uploads, [])

    def test_read_multipart_uploads_rejects_malformed_and_oversized_inputs(self) -> None:
        valid_body = (
            b"--B\r\n"
            b'Content-Disposition: form-data; name="a"\r\n\r\n'
            b"ok\r\n"
            b"--B--\r\n"
        )
        bad_cases = [
            ("text/plain", valid_body),
            ("multipart/form-data-extra; boundary=B", valid_body),
            ("multipart/form-data", valid_body),
            ('multipart/form-data; boundary=""', valid_body),
            ('multipart/form-data; boundary="   "', valid_body),
            ("multipart/form-data; boundary=B\r\nX-Evil: 1", valid_body),
            ("multipart/form-data; boundary=B", b""),
            ("multipart/form-data; boundary=B", b"not a multipart payload"),
            ("multipart/form-data; boundary=B", b"--B--\r\n"),
            # Truncated body missing closing --B--
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="a"\r\n\r\nhello\r\n',
            ),
            # Missing blank line between part headers and next boundary
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="a"\r\n'
                b'--B\r\nContent-Disposition: form-data; name="b"\r\n\r\nval\r\n--B--\r\n',
            ),
            # Invalid base64 Content-Transfer-Encoding payload
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="f"; filename="a.bin"\r\n'
                b"Content-Transfer-Encoding: base64\r\n\r\n!!!bad-base64!!!\r\n--B--\r\n",
            ),
        ]
        for ct, body in bad_cases:
            req = self._make_request(ct, body)
            fields, uploads, status = asyncio.run(
                dashboard_module._read_multipart_uploads(req, max_bytes=4096)
            )
            self.assertEqual((fields, uploads, status), ({}, [], 400), f"expected 400 for ct={ct!r}, body={body!r}")

        # Exceeding max_bytes returns 413
        req_big = self._make_request("multipart/form-data; boundary=B", valid_body)
        self.assertEqual(
            asyncio.run(dashboard_module._read_multipart_uploads(req_big, max_bytes=16)),
            ({}, [], 413),
        )

if __name__ == "__main__":
    unittest.main()
