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
    # Seed realistic 4-level operational logs for /dashboard/admin/logs snapshot
    seed_logs = [
        (
            "info", "relay", "wechat.inbound", "微信云托管 → 入站接收",
            "收到文本消息（transport=json，source=other）",
            {"msg_type": "text", "transport": "json", "text_len": 14, "reader_hash": "r#7f3a12bc"},
            1, None, None, None, None, now - 420,
        ),
        (
            "info", "filter", "filter.classified", "Filter → 进入提问队列",
            "消息归类为普通提问，创建立即抢占批次 #1（第 1 代）",
            {"category": "question", "reason": "valid_text", "batch_status": "processing", "gen": 1},
            1, 1, None, None, None, now - 419.8,
        ),
        (
            "debug", "tier1", "tier1a.alias_miss", "",
            "Tier 1a 精确别名未命中（已校验 3 条固定模板）",
            {"preset_count": 3, "text_len": 14},
            1, 1, None, None, 2, now - 419.5,
        ),
        (
            "info", "tier1", "tier1b.decided", "Tier 1b 决策 → Tier 2 RAG",
            "决策模型判定 public_qa（无匹配固定模板），交由 Tier 2 检索",
            {"decision_route": "public_qa", "decision_preset_id": "none", "confidence": 0.91},
            1, 1, None, None, 1180, now - 418.2,
        ),
        (
            "debug", "tier2", "tier2.retrieved", "",
            "向量检索召回 4 块，3 块通过相似度阈值 0.35",
            {"top_k": 4, "min_score": 0.35, "candidates": [{"doc_title": "0. 常见问题", "section_title": "研讨室预约规则", "score": 0.88, "passed": True}]},
            1, 1, None, None, 310, now - 417.8,
        ),
        (
            "info", "tier2", "tier2.completed", "Tier 2 RAG → 简短答复",
            "命中《0. 常见问题 / 研讨室预约规则》，生成已核对引用答复",
            {"stage_path": "tier2_short", "section_title": "研讨室预约规则", "reply_len": 64},
            1, 1, None, None, 890, now - 416.9,
        ),
        (
            "info", "outbound", "outbound.sent", "自动回复 → 微信出站成功",
            "客服消息实发成功（trigger=tier2_short，errcode=0）",
            {"trigger_kind": "tier2_short", "errcode": 0, "reply_len": 64},
            1, 1, None, 1, 142, now - 416.5,
        ),
        (
            "warning", "llm", "llm.candidate_failed", "模型路由 → 候选失败重试",
            "槽位 tier1_decision 主模型 decision-primary 超时，切换至备选模型（1/2）",
            {"slot": "tier1_decision", "model_id": "decision-primary", "code": "timeout", "attempt": 1},
            4, 4, None, None, 3005, now - 240,
        ),
        (
            "info", "llm", "llm.failover_ok", "模型路由 → 备选模型接管",
            "槽位 tier1_decision 备选模型 deepseek-chat 接管成功（2/2）",
            {"slot": "tier1_decision", "used_model": "deepseek-chat", "attempt": 2},
            4, 4, None, None, 780, now - 239,
        ),
        (
            "warning", "outbound", "outbound.rejected", "微信出站 → 接口拒收",
            "微信客服接口返回非零状态（errcode=45015，超过 48 小时互动窗口）",
            {"errcode": 45015, "errmsg": "response time out", "trigger_kind": "staff_case_reply"},
            None, None, 3, 2, 165, now - 120,
        ),
        (
            "error", "monitor", "monitor.service_down", "服务监控 → 依赖不可用",
            "依赖项 rag_embedding_api 探活失败：上游返回 HTTP 502 Bad Gateway",
            {"service_key": "rag_embedding_api", "http_status": 502, "error_code": "http_502"},
            None, None, None, None, 2140, now - 45,
        ),
    ]
    for lv, comp, evt, flow, summ, det, seq, bid, cid, rid, dur, ts in seed_logs:
        store.record_system_log(
            level=lv,
            component=comp,
            event=evt,
            flow_stage=flow,
            summary=summ,
            detail=det,
            seq=seq,
            batch_id=bid,
            case_id=cid,
            reply_id=rid,
            duration_ms=dur,
            created_at_epoch=ts,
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
        response_status: int | None = None

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        if response_status is None or not 200 <= response_status < 300:
            raise RuntimeError(f"HTTP {response_status} for {target}")
        return body.decode("utf-8")


def _basic(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / ".tmp" / "snapshots")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp, SupportStore(Path(tmp) / "s.sqlite") as store:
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
        librarian = _basic("librarian", "l-pw")
        admin = _basic("admin", "a-pw")
        pages = {
            "librarian": ("/dashboard/librarian", librarian),
            "librarian-cases": ("/dashboard/librarian?view=cases", librarian),
            "librarian-inbox": ("/dashboard/librarian?view=inbox", librarian),
            "admin": ("/dashboard/admin", admin),
            "logs": ("/dashboard/admin/logs", admin),
            "users": ("/dashboard/admin/users", admin),
            "presets": ("/dashboard/presets", librarian),
            "login": ("/dashboard/login", admin),
        }
        for name, (target, auth) in pages.items():
            snapshot = out / f"{name}.html"
            snapshot.unlink(missing_ok=True)
            html = client.get(target, auth)
            # file:// snapshots cannot reach server routes; point fonts & assets at repo copies.
            html = html.replace(
                "/dashboard/static/fonts/",
                (Path(__file__).resolve().parent / "fonts").as_uri() + "/",
            )
            html = html.replace(
                "/dashboard/static/assets/",
                (ROOT / "support_backend" / "assets").as_uri() + "/",
            )
            snapshot.write_text(html, encoding="utf-8")
            print(name, len(html))


if __name__ == "__main__":
    main()
