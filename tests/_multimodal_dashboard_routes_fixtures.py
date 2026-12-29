from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient, _basic_auth

_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

_JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

_GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"

_WEBP_BYTES = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x000\x01\x00\x9d\x01*\x01\x00"

_SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

_FORBIDDEN_LIBRARIAN_JARGON = (
    "字节",
    "UTF-8",
    "OpenID",
    "Markdown",
    "CSV",
    "影子",
    "灰度",
    "热重载",
    "热卸载",
    "环境变量",
    "SUPPORT_DASHBOARD_",
    "1. 标准模板",
    "preset_id",
    "登录会话",
)

def _multipart_body(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes, str]] | None = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data payload with optional `(field_name, filename, data, content_type)` items."""
    boundary = "----MultimodalRouteTestBoundary9942"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    for field_name, filename, data, ctype in (files or []):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"

class _BaseMultimodalRouteTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = [1_750_000_000.0]
        self.store = SupportStore(self.root / "support.sqlite", clock=lambda: self.now[0])
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, bytes, str, str]] = []
        self.text_ok = True
        self.image_ok = True

        def _send_text(reader_id: str, content: str) -> dict[str, object]:
            self.sent_texts.append((reader_id, content))
            if self.text_ok:
                return {"ok": True, "errcode": 0, "errmsg": "ok", "mode": "direct_https", "duration_ms": 15}
            return {"ok": False, "errcode": 45015, "errmsg": "text_failed", "mode": "direct_https", "duration_ms": 15}

        def _send_image(reader_id: str, image_bytes: bytes, filename: str, mime_type: str) -> dict[str, object]:
            self.sent_images.append((reader_id, image_bytes, filename, mime_type))
            if self.image_ok:
                return {
                    "ok": True,
                    "errcode": 0,
                    "errmsg": "ok",
                    "media_id": "wx_media_123",
                    "mode": "direct_https",
                    "duration_ms": 25,
                }
            return {"ok": False, "errcode": 40007, "errmsg": "image_failed", "mode": "direct_https", "duration_ms": 25}

        self.pipeline = SupportPipeline(
            self.store,
            send_text_fn=_send_text,
            send_image_fn=_send_image,
        )
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.relay_store.record_event(
            {"msg_id": "relay-mm-1", "msg_type": "text", "from_user": "o_mm_r1", "content": "你好"},
            client_ip="127.0.0.1",
        )
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        self.client = _ASGIClient(self.app)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _headers(
        self,
        user: str = "librarian",
        password: str = "librarian-test-password",
        *,
        same_origin: bool = False,
        accept: str | None = None,
        content_type: str | None = None,
    ) -> dict[str, str]:
        headers = {"authorization": _basic_auth(user, password)}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
        if accept:
            headers["accept"] = accept
        if content_type:
            headers["content-type"] = content_type
        return headers

    def _seed_reader_case_and_event(self, reader_id: str = "o_mm_reader_1") -> tuple[int, int]:
        res = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "text",
                "msg_id": f"msg-{reader_id}-{len(self.sent_texts)}-{self.now[0]}",
                "content": "请问借书卡丢了去哪里补办？",
            },
            FilterDecision(category="question", reason="normal", normalized_text="请问借书卡丢了去哪里补办"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id=reader_id,
            summary="借书卡补办咨询",
            latest_message="请问借书卡丢了去哪里补办？",
            case_kind="staff_todo",
            now_epoch=self.now[0],
        )
        with self.store._lock:
            with self.store._conn:
                self.store._conn.execute(
                    "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                    (case.case_id, res.seq),
                )
        return case.case_id, res.seq
