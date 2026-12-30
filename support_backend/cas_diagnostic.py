"""Temporary, single-process CAS self-check. Serve only behind the admin auth_request gate."""

import asyncio
from hashlib import sha256
import re
import secrets
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response


from frontend.cas_diagnostic import render_index, render_result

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
        return HTMLResponse(render_index(request.query_params.get("error", ""), _PATH), headers=_HEADERS)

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
        response = HTMLResponse(render_result(fields, _PATH), headers=_HEADERS)
        response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return response

    return app
