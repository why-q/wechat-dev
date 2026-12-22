"""Run the real dashboard on loopback with disposable data and no upstream clients."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://{HOST}:{PORT}"
PASSWORD = "demo1234"


def _offline(event: str, args: tuple) -> None:
    # Also cover manual probes and any provider entered during the demo.
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen"}:
        raise PermissionError("演示站不连接外部服务")


def _local_delivery(reader_id: str, content: str | bytes, *image_metadata: str) -> dict:
    # The pipeline stores the text, image and delivery state in the temporary workspace.
    return {"ok": True, "errcode": 0, "mode": "demo"}


def _seed_dashboard(store, password: str) -> None:
    from support_backend.auth import ALL_LIBRARIAN_PERMISSIONS

    store.create_dashboard_user(
        username="desk", password=password, display_name="服务台值班员",
        department="circulation", permissions=ALL_LIBRARIAN_PERMISSIONS,
    )
    store.create_dashboard_user(
        username="tech", password=password, display_name="技术支持馆员", department="technology",
    )
    store.create_announcement(
        title="期末延长开放期间的值班交接", is_pinned=True, author_username="admin",
        content="交班前请核对未结工单。需要下一班继续跟进的事项，请写明校区、地点和已处理的步骤。",
    )
    store.create_staff_feedback(
        category="suggestion", title="希望能按校区筛选值班记录", page_context="馆员工作台 · 待办工单",
        content="两边校区轮班交接时，想先核对自己所在校区还没办完的事。",
        submitter_username="desk", submitter_display_name="服务台值班员",
    )
    store.create_preset_draft(
        preset_id="preset_lost_found", title="失物招领查询", created_by="desk",
        source_question="耳机可能落在阅览室了，去哪里问？", aliases=["失物招领在哪里", "物品遗失怎么找"],
        applicability="读者咨询馆内失物查询方式。",
        body="请到所在校区的服务台询问，说明遗失时间、地点和物品特征。认领时请携带有效证件。",
    )
    store.record_learned_rule_candidate(
        target_kind="preset", target_id="preset_opening_hours", normalized_pattern="周末几点开门",
        raw_example="周末几点开门？", reader_hash="demo-hours", confidence=0.91, auto_eligible=False,
    )
    store.record_service_health_checks([
        {"service_key": "sqlite_store", "status": "ok", "summary": "演示库读写正常", "latency_ms": 3},
        {"service_key": "wechat_api", "status": "unconfigured", "summary": "演示站未连接公众号"},
    ])
    store.record_system_log(
        level="info", component="system", event="demo.ready", summary="本机演示站已就绪，回复仅保存在演示库。",
    )


def _create_app(store, *, public_origin: str = "", password: str = PASSWORD):
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse, RedirectResponse
    from starlette.datastructures import Headers, MutableHeaders
    from support_backend import SupportPipeline
    from support_backend.assets_migration import migrate_runtime_assets
    from support_backend.dashboard import create_dashboard_router
    from support_backend.presets import PresetCatalog
    from support_backend.responder import SupportResponder
    from sample_inbox import seed_inbox

    if public_origin and (password == PASSWORD or len(password) < 16 or not public_origin.startswith("https://")):
        raise ValueError("公网演示须使用 HTTPS 和独立的强密码")
    origin = public_origin or ORIGIN
    authority = urlsplit(origin).netloc
    work = store.db_path.parent
    corpus = ROOT / "rag-poc" / "corpus"
    seeds = ROOT / "data" / "seed-assets"
    report = migrate_runtime_assets(runtime_root=work, static_corpus_dir=corpus, seed_assets_dir=seeds)
    for category, result in report["categories"].items():
        if result["errors"]:
            raise RuntimeError(f"演示资料初始化失败：{category}，{result['errors']}")
    branding = work / "policies" / "site_branding.md"
    text = branding.read_text(encoding="utf-8").replace("图书馆智能客服", "智能客服演示站")
    branding.write_text(text, encoding="utf-8")
    seed_inbox(store)
    _seed_dashboard(store, password)

    responder = SupportResponder(
        store=store, preset_catalog=PresetCatalog.from_dir(work / "presets"),
        corpus_dir=corpus, dynamic_corpus_dir=work / "corpus", dynamic_presets_dir=work / "presets",
        templates_dir=work / "templates", filters_dir=work / "filters", prompts_dir=work / "prompts",
        policies_dir=work / "policies", seed_assets_dir=seeds, tier2_enabled=False,
        runtime_index_dir=work / "index_v2", baseline_index_dir=work / "baseline",
    )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.support_responder = responder
    app.state.support_pipeline = SupportPipeline(
        store, responder=responder, send_text_fn=_local_delivery, send_image_fn=_local_delivery,
    )
    app.state.media_store = store.media_store
    app.state.staff_feedback_media_store = store.staff_feedback_media_store
    dashboard_origin = f"https://{authority}"
    app.include_router(create_dashboard_router(admin_password=password, public_origin=dashboard_origin))

    @app.get("/")
    async def index():
        return RedirectResponse("/dashboard/login")

    async def loopback(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        headers = Headers(scope=scope)
        if headers.getlist("host") != [authority]:
            return await PlainTextResponse("无效的演示站地址", 400)(scope, receive, send)
        if scope["method"] == "POST":
            if headers.getlist("origin") != [origin]:
                return await PlainTextResponse("仅限演示站内操作", 403)(scope, receive, send)
            if scope["path"] in {"/dashboard/admin/monitor/probe", "/dashboard/admin/models/probe"}:
                return await PlainTextResponse("演示站不探测外部服务，请返回上一页。", 403)(scope, receive, send)
            if not public_origin:
                MutableHeaders(scope=scope)["origin"] = dashboard_origin
        scope["scheme"] = "https"

        async def send_demo(message):
            # Cookies span ports. Nginx maps only these prefixed names back on ingress.
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (key, b"demo_" + value if key == b"set-cookie" else value)
                    for key, value in message["headers"]
                ]
            await send(message)

        await app(scope, receive, send_demo if public_origin else send)

    return loopback


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-origin", default="", help="HTTPS origin of the dedicated Nginx demo listener")
    public_origin = parser.parse_args().public_origin
    password = PASSWORD
    if public_origin:
        password = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "password").read_text(encoding="utf-8").strip()
    # Never import the relay or inherit its paths, credentials or model configuration.
    os.environ.clear()
    sys.addaudithook(_offline)
    sys.path.insert(0, str(ROOT))
    import uvicorn
    from support_backend import SupportStore

    with TemporaryDirectory(prefix="library-demo-") as tmp, SupportStore(Path(tmp) / "demo.sqlite") as store:
        app = _create_app(store, public_origin=public_origin, password=password)
        if not public_origin:
            print(f"演示站 {ORIGIN}  流通部 desk / 技术部 tech / 管理员 admin，演示密码 {PASSWORD}。重启重置。")
        uvicorn.run(app, host=HOST, port=8766 if public_origin else PORT, proxy_headers=False, loop="asyncio", ws="none")


if __name__ == "__main__":
    main()
