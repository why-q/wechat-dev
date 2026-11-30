"""Render dashboard pages with realistic seeded data into static HTML snapshots.

Usage:
    uv run python docs/dashboard-demo/render_snapshots.py [out_dir]

Then screenshot with headless Chromium, e.g.:
    chrome --headless --screenshot=out.png --window-size=1440,1800 file:///.../librarian.html
"""

from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI  # noqa: E402

from support_backend import SupportPipeline, SupportStore  # noqa: E402
from support_backend.dashboard import create_dashboard_router  # noqa: E402
from support_backend.filters import FilterDecision  # noqa: E402

ACCOUNT = "official-account"

QUESTIONS = [
    ("o-reader-01", "请问周末图书馆几点开门？"),
    ("o-reader-02", "研讨室怎么预约，最多能约几个小时"),
    ("o-reader-03", "我的书快到期了，可以在线续借吗？"),
    ("o-reader-04", "校外人员可以办理借阅证吗"),
    ("o-reader-05", "三楼自习区的空调太冷了"),
    ("o-reader-06", "电子资源在校外怎么访问，VPN 登不上"),
    ("o-reader-07", "预约的书到馆了在哪里取"),
    ("o-reader-08", "借阅证丢了怎么挂失补办？"),
    ("o-reader-09", "古籍阅览室需要提前申请吗"),
    ("o-reader-10", "论文查重在哪里提交"),
]


def _seed(store: SupportStore) -> None:
    now = time.time()
    for idx, (reader, text) in enumerate(QUESTIONS):
        store.ingest_event(
            {
                "to_user": ACCOUNT,
                "from_user": reader,
                "msg_type": "text",
                "msg_id": f"m-{idx}",
                "content": text,
            },
            FilterDecision(category="question", reason="seed", normalized_text=text),
            received_at_epoch=now - (len(QUESTIONS) - idx) * 900,
        )
    for idx, text in enumerate(["建议三楼增加电源插座", "希望延长考试周的闭馆时间到 23:00"]):
        store.ingest_event(
            {
                "to_user": ACCOUNT,
                "from_user": f"o-fb-{idx}",
                "msg_type": "text",
                "msg_id": f"fb-{idx}",
                "content": text,
            },
            FilterDecision(category="feedback", reason="seed", normalized_text=text),
            received_at_epoch=now - idx * 1800,
        )
    store.ingest_event(
        {"to_user": ACCOUNT, "from_user": "o-menu", "msg_type": "event", "event": "VIEW", "content": ""},
        FilterDecision(category="unsupported", reason="event", normalized_text=""),
    )
    store.create_staff_case(
        account_id=ACCOUNT,
        reader_id="o-emergency",
        summary="二楼东侧有读者晕倒，需要协助",
        latest_message="二楼东侧有读者晕倒了，现场没有工作人员，怎么办？",
        case_kind="emergency",
        now_epoch=now - 300,
    )
    cases = [
        ("o-reader-08", "借阅证遗失补办", "借阅证丢了怎么挂失补办？卡里还有押金。"),
        ("o-reader-05", "三楼自习区空调温度过低", "三楼自习区的空调太冷了，能不能调高一点"),
        ("o-reader-06", "校外访问电子资源失败", "电子资源在校外怎么访问，VPN 登不上，提示账号无权限"),
        ("o-reader-11", "图书污损赔偿咨询", "借的书不小心被水泡了，需要怎么赔偿？"),
        ("o-reader-12", "座位被长期占用", "四楼靠窗座位每天都被书包占着，人却不在"),
    ]
    for offset, (reader, summary, message) in enumerate(cases):
        store.create_staff_case(
            account_id=ACCOUNT,
            reader_id=reader,
            summary=summary,
            latest_message=message,
            case_kind="staff_todo",
            now_epoch=now - 3600 * (offset + 1),
        )
    store.enroll_allowlist(account_id=ACCOUNT, reader_id="o-reader-01", source="admin")
    store.enroll_allowlist(account_id=ACCOUNT, reader_id="o-reader-02", source="admin")
    routes = [
        ("tier1_alias", "public_qa", 0.97, "开放时间"),
        ("tier2_short", "public_qa", 0.88, "研讨室预约规则"),
        ("tier2_short", "public_qa", 0.91, "续借规则"),
        ("fallback", "staff", 0.42, ""),
        ("tier2_short", "public_qa", 0.79, "借阅证办理"),
    ]
    for idx, (stage, route, conf, title) in enumerate(routes):
        store.record_triage_run(
            batch_id=idx + 1,
            account_id=ACCOUNT,
            reader_id=QUESTIONS[idx][0],
            generation=1,
            clarified_already=False,
            stage_path=stage,
            decision_route=route,
            decision_confidence=conf,
            decision_duration_ms=900 + idx * 170,
            section_title=title,
            reply_preview="周一至周日 8:00–22:00 开放，法定节假日另行通知。" if title else "",
        )


class _Client:
    def __init__(self, app: FastAPI):
        self.app = app

    def get(self, target: str, auth: str) -> str:
        path, _, query = target.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(b"host", b"dashboard.example"), (b"authorization", auth.encode())],
            "client": ("127.0.0.1", 1),
            "server": ("dashboard.example", 443),
            "state": {},
        }
        body = bytearray()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        return body.decode("utf-8")


def _basic(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".tmp" / "snapshots")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        store = SupportStore(Path(tmp) / "s.sqlite")
        _seed(store)
        app = FastAPI()
        app.include_router(
            create_dashboard_router(
                admin_password="a-pw",
                librarian_password="l-pw",
                public_origin="https://dashboard.example",
            )
        )
        app.state.support_pipeline = SupportPipeline(store)
        client = _Client(app)
        admin = _basic("admin", "a-pw")
        pages = {
            "librarian": "/dashboard/librarian",
            "librarian-cases": "/dashboard/librarian?view=cases",
            "librarian-inbox": "/dashboard/librarian?view=inbox",
            "admin": "/dashboard/admin",
            "users": "/dashboard/admin/users",
            "presets": "/dashboard/presets",
            "login": "/dashboard/login",
        }
        for name, target in pages.items():
            html = client.get(target, admin)
            # file:// snapshots cannot reach server routes; point fonts & assets at repo copies.
            html = html.replace(
                "/dashboard/static/fonts/",
                (Path(__file__).resolve().parent / "fonts").as_uri() + "/",
            )
            html = html.replace(
                "/dashboard/static/assets/",
                (ROOT / "support_backend" / "assets").as_uri() + "/",
            )
            (out / f"{name}.html").write_text(html, encoding="utf-8")
            print(name, len(html))


if __name__ == "__main__":
    main()
