"""Temporary, single-process CAS self-check. Serve only behind the admin auth_request gate."""

import asyncio
from hashlib import sha256
from html import escape
import re
import secrets
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from frontend.assets import load_style

from . import cas


_PATH = "/dashboard/admin/sso-check"
_COOKIE = "__Host-stu_cas_check"
_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
}
_STYLE = load_style("cas-diagnostic.css")


def _page(content: str, action: str, label: str) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>汕大单点登录诊断 · 图书馆工作台</title><style>{_STYLE}</style>'
        f'<main><h1>汕大单点登录诊断</h1>{content}<a href="{action}">{label}</a></main></html>',
        headers=_HEADERS,
    )


def _result(fields: list[tuple[str, str]]) -> HTMLResponse:
    rows = "".join(
        f'<tr><th scope="row">{escape(name)}</th><td><details><summary>查看</summary>'
        f'{escape(value) if value else "（空值）"}</details></td></tr>' for name, value in fields
    )
    summary = "校方认证成功。本次只有账号可展示。" if len(fields) == 1 else "校方认证成功。点「查看」核对每个字段的值。"
    return _page(
        f'<p>{summary}</p><table><thead><tr><th>字段名</th><th>本次返回值</th></tr></thead>'
        f'<tbody>{rows}</tbody></table><small>如需反馈，只发字段名，不要发送个人信息。刷新后结果失效。</small>',
        _PATH, "结束查看",
    )


def create_app(origin: str) -> FastAPI:
    public = urlsplit(origin)
    if public.scheme != "https" or not public.hostname or public.username is not None or origin != f"https://{public.netloc}":
        raise ValueError("An HTTPS origin is required")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    pending: dict[str, str] = {}
    results: dict[str, list[tuple[str, str]]] = {}

    def service(state: str) -> str:
        return f"{origin}{_PATH}/callback?state={state}"

    def retry(reason: str = "expired") -> Response:
        return RedirectResponse(f"{_PATH}?error={reason}", status_code=303, headers=_HEADERS)

    @app.get(_PATH)
    async def index(request: Request) -> Response:
        errors = {
            "expired": "请求已过期或已使用。请在同一浏览器中重新认证。",
            "invalid": "校方未接受本次票据，请重新认证。",
            "unavailable": "未能取得有效的校方响应，请稍后再试。",
        }
        error = errors.get(request.query_params.get("error", ""))
        return _page(
            (f'<p role="alert">{error}</p>' if error else '')
            + '<p>查看学校统一认证为你的账号返回了哪些字段，例如所属单位或人员类别。</p>'
            '<small>只在 sso.stu.edu.cn 输入校内密码。请在 5 分钟内完成认证。'
            '本次诊断不会绑定账号或改变工作台权限。</small>',
            f"{_PATH}/start", "前往汕大认证",
        )

    @app.get(_PATH + "/start")
    async def start() -> Response:
        nonce = secrets.token_urlsafe(32)
        state = sha256(nonce.encode()).hexdigest()
        pending[nonce] = state
        asyncio.get_running_loop().call_later(300, pending.pop, nonce, None)
        response = RedirectResponse(cas.login_url(service(state)), status_code=303, headers=_HEADERS)
        response.set_cookie(_COOKIE, nonce, path="/", max_age=300, secure=True, httponly=True, samesite="lax")
        return response

    @app.get(_PATH + "/callback")
    async def callback(request: Request) -> Response:
        nonce = request.headers.get("x-diagnostic-nonce", "")
        state = pending.get(nonce)
        if not state or request.query_params.getlist("state") != [state]:
            return retry()
        del pending[nonce]
        tickets = request.query_params.getlist("ticket")
        if len(tickets) != 1 or not re.fullmatch(r"[!-~]{1,1024}", tickets[0]):
            return retry("invalid")
        try:
            fields = await asyncio.to_thread(cas.diagnose_ticket, service(state), tickets[0])
        except cas.CasError:
            return retry("unavailable")
        if not fields:
            return retry("invalid")
        # Exchange the ticket URL for a clean, single-use page without persisting the result.
        results[nonce] = fields
        asyncio.get_running_loop().call_later(30, results.pop, nonce, None)
        return RedirectResponse(f"{_PATH}/result", status_code=303, headers=_HEADERS)

    @app.get(_PATH + "/result")
    async def result(request: Request) -> Response:
        fields = results.pop(request.headers.get("x-diagnostic-nonce", ""), None)
        if not fields:
            return retry()
        response = _result(fields)
        response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    return app
