import asyncio
import hashlib
import os
import time
import unittest
import xml.etree.ElementTree as ET
from urllib.parse import urlencode
import app as wechat_app

os.environ["WECHAT_TOKEN"] = "test-only-token"

_TOKEN = "test-only-token"

def _signed_query(*, timestamp: str | None = None, **extra: str) -> str:
    ts = str(int(time.time())) if timestamp is None else timestamp
    nonce = "test-nonce"
    signature = hashlib.sha1("".join(sorted((_TOKEN, ts, nonce))).encode()).hexdigest()
    values = {"timestamp": ts, "nonce": nonce, "signature": signature}
    values.update(extra)
    return urlencode(values)

def _message_xml(
    msg_type: str,
    *,
    reader: str = "reader-id-not-for-display",
    official: str = "official-account-id",
    text: str = "你好",
    message_id: str = "12345",
) -> bytes:
    root = ET.Element("xml")
    fields = [
        ("ToUserName", official),
        ("FromUserName", reader),
        ("CreateTime", "1792000000"),
        ("MsgType", msg_type),
    ]
    if msg_type == "text":
        fields.extend((("Content", text), ("MsgId", message_id)))
    else:
        fields.append(("Event", "subscribe"))
    for key, value in fields:
        ET.SubElement(root, key).text = value
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)

class _ASGIClient:
    def __init__(self, application):
        self.application = application
        self.response_body_sent = False

    def request(self, *args, **kwargs):
        return asyncio.run(self.async_request(*args, **kwargs))

    async def async_request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        host: str = "localhost",
        client: tuple[str, int] = ("127.0.0.1", 12345),
        server: tuple[str, int] = ("127.0.0.1", 8000),
    ):
        self.response_body_sent = False
        response_start = {}
        response_body = bytearray()
        sent_request = False
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": [
                (b"host", host.encode("ascii")),
                (b"content-type", b"application/xml"),
                *[(key.lower().encode("ascii"), value.encode("utf-8")) for key, value in (headers or {}).items()],
            ],
            "client": client,
            "server": server,
            "state": {},
        }

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    self.response_body_sent = True
        await self.application(scope, receive, send)
        return _Response(
            status_code=response_start["status"],
            headers={key.decode().lower(): value.decode() for key, value in response_start["headers"]},
            body=bytes(response_body),
        )

class _Response:
    def __init__(self, *, status_code: int, headers: dict[str, str], body: bytes):
        self.status_code = status_code
        self.headers = headers
        self.body = body
        self.text = body.decode("utf-8")

class _CallbackDashboardTestsSupport(unittest.TestCase):
    def setUp(self):
        with wechat_app._MESSAGE_LOCK:
            wechat_app._MESSAGES.clear()
            wechat_app._MESSAGE_IDS.clear()
        with wechat_app._ACCESS_TOKEN_LOCK:
            wechat_app._ACCESS_TOKEN = None
            wechat_app._ACCESS_TOKEN_EXPIRES_AT = 0.0
        self.client = _ASGIClient(wechat_app.app)
        wechat_app.app.state.rag_responder = None
