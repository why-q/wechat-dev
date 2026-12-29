from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Callable

from support_backend.media import MAX_IMAGE_BYTES, MediaValidationError


@dataclass(frozen=True)
class RelayClientSettings:
    access_token_refresh_margin_seconds: int
    pic_url_http_timeout_seconds: float
    media_http_timeout_seconds: float
    retryable_token_errcodes: frozenset[int]
    max_image_bytes: int
    max_upstream_response_bytes: int
    max_customer_message_bytes: int


@dataclass(frozen=True)
class RelayClientDependencies:
    app_id: Callable[[], str]
    app_secret: Callable[[], str]
    request_json: Callable[..., dict[str, object]]
    urlopen: Callable[..., Any]
    url_request: Callable[..., Any]
    urlencode: Callable[..., str]
    http: Any
    url_error: type[Exception]
    time: Any
    settings: Callable[[], RelayClientSettings]
    build_ssrf_safe_opener: Callable[..., Any]
    is_allowed_wechat_pic_url: Callable[..., bool]
    validate_image_bytes: Callable[..., Any]
    wechat_delivery_reason: Callable[..., str]
    build_multipart_image_body: Callable[..., tuple[bytes, str]]
    truncate_utf8: Callable[..., bytes]


def sanitize_multipart_filename(
    filename: str, *, mime_type: str, mime_to_ext: dict[str, str], safe_filename_re: Any
) -> str:
    ext = mime_to_ext.get((mime_type or "").strip().lower(), ".png")
    raw = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    ascii_stem = "".join(ch for ch in stem if ch.isascii())
    cleaned = safe_filename_re.sub("_", ascii_stem).strip("_-")[:64].strip("_-")
    if not cleaned:
        cleaned = "reply"
    return f"{cleaned}{ext}"


def build_multipart_image_body(
    image_bytes: bytes,
    *,
    filename: str,
    mime_type: str,
    field_name: str,
    mime_to_ext: dict[str, str],
    safe_filename_re: Any,
    safe_mime_re: Any,
    uuid4: Callable[[], Any],
) -> tuple[bytes, str]:
    raw_mime = (mime_type or "").strip().lower()
    safe_mime = raw_mime if safe_mime_re.match(raw_mime) else "application/octet-stream"
    safe_filename = sanitize_multipart_filename(
        filename,
        mime_type=safe_mime,
        mime_to_ext=mime_to_ext,
        safe_filename_re=safe_filename_re,
    )
    raw_field = "".join(ch for ch in str(field_name or "") if ch.isascii())
    safe_field = safe_filename_re.sub("_", raw_field).strip("_-") or "media"
    payload = bytes(image_bytes)
    boundary = f"----WeChatRelayBoundary{uuid4().hex}"
    while boundary.encode("ascii") in payload:
        boundary = f"----WeChatRelayBoundary{uuid4().hex}"
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_filename}"\r\n'
        f"Content-Type: {safe_mime}\r\n"
        f"\r\n"
    ).encode("ascii")
    trailer = f"\r\n--{boundary}--\r\n".encode("ascii")
    return header + payload + trailer, f"multipart/form-data; boundary={boundary}"


def request_json(
    url: str,
    payload: dict[str, object] | None = None,
    *,
    max_bytes: int,
    http_timeout_seconds: float,
    url_request: Callable[..., Any],
    urlopen: Callable[..., Any],
) -> dict[str, object]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = url_request(url, data=data, headers=headers)
    with urlopen(req, timeout=http_timeout_seconds) as response:
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"WeChat API response exceeded {max_bytes} bytes")
        result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("WeChat API returned a non-object response")
    return result


class WeChatCredentialsMissingError(RuntimeError):
    """Raised when direct WeChat API credentials are unavailable."""


class WeChatTransportError(RuntimeError):
    """Raised when a direct WeChat API request fails without a valid errcode."""


class WeChatDirectClient:
    _TRANSIENT_SEND_RETRY_DELAY_SECONDS = 0.5

    def __init__(self, dependencies: RelayClientDependencies) -> None:
        self._dependencies = dependencies
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at = 0.0

    def reset_cache(self) -> None:
        with self._lock:
            self._access_token = None
            self._expires_at = 0.0

    def invalidate_if_matches(self, failed_token: str) -> None:
        with self._lock:
            if self._access_token == failed_token:
                self._access_token = None
                self._expires_at = 0.0

    def _get_access_token(self, *, force_refresh: bool = False) -> str:
        settings = self._dependencies.settings()
        with self._lock:
            if not force_refresh and self._access_token and self._dependencies.time.monotonic() < self._expires_at:
                return self._access_token
            if not self._dependencies.app_id() or not self._dependencies.app_secret():
                raise WeChatCredentialsMissingError("WeChat API credentials are unavailable")
            query = self._dependencies.urlencode({
                "grant_type": "client_credential",
                "appid": self._dependencies.app_id(),
                "secret": self._dependencies.app_secret(),
            })
            try:
                result = self._dependencies.request_json(f"https://api.weixin.qq.com/cgi-bin/token?{query}")
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None
            errcode = result.get("errcode", 0)
            if isinstance(errcode, bool) or errcode != 0:
                raise WeChatTransportError(
                    f"token_errcode_{errcode}" if type(errcode) is int else "token_rejected"
                )
            token = result.get("access_token")
            expires_in = result.get("expires_in")
            if not isinstance(token, str) or not token or type(expires_in) is not int or expires_in <= 0:
                raise WeChatTransportError("token_incomplete")
            self._access_token = token
            self._expires_at = self._dependencies.time.monotonic() + max(
                expires_in - settings.access_token_refresh_margin_seconds, 1
            )
            return token

    def _download_wechat_pic_url(
        self,
        pic_url: str,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
        retry_transient: bool = True,
    ) -> bytes:
        settings = self._dependencies.settings()
        clean_url = pic_url.strip() if isinstance(pic_url, str) else ""
        if (
            not clean_url
            or not clean_url.lower().startswith(("http://", "https://"))
            or not self._dependencies.is_allowed_wechat_pic_url(clean_url)
        ):
            raise WeChatTransportError("disallowed_pic_url")
        req = self._dependencies.url_request(
            clean_url,
            headers={"User-Agent": "WeChatRelay/1.0"},
            method="GET",
        )
        opener = self._dependencies.build_ssrf_safe_opener(allow_private=False)
        while True:
            try:
                with opener.open(req, timeout=settings.pic_url_http_timeout_seconds) as response:
                    raw = response.read(max_bytes + 1)
                break
            except Exception as exc:
                reason = exc.reason if isinstance(exc, self._dependencies.url_error) else exc
                if not retry_transient or not isinstance(
                    reason,
                    (TimeoutError, ConnectionError, self._dependencies.http.client.IncompleteRead),
                ):
                    raise WeChatTransportError(f"pic_url_{type(exc).__name__}") from None
                retry_transient = False
                if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                    self._dependencies.time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
        if len(raw) > max_bytes:
            raise WeChatTransportError("pic_url_image_too_large")
        try:
            self._dependencies.validate_image_bytes(raw, max_bytes=max_bytes)
        except MediaValidationError as exc:
            raise WeChatTransportError(f"pic_url_{exc}") from None
        return bytes(raw)

    def download_media(self, media_id: str, pic_url: str = "") -> bytes:
        settings = self._dependencies.settings()
        clean_media_id = media_id.strip() if isinstance(media_id, str) else ""
        clean_pic_url = pic_url.strip() if isinstance(pic_url, str) else ""
        last_error = ""
        creds_missing = False
        retry_pic_url = True

        if clean_media_id:
            for attempt in range(2):
                retry_pic_url = attempt == 0
                try:
                    token = self._get_access_token()
                except WeChatCredentialsMissingError:
                    creds_missing = True
                    last_error = "credentials_missing"
                    break
                except WeChatTransportError as exc:
                    last_error = str(exc) or "token_error"
                    break
                query = self._dependencies.urlencode({"access_token": token, "media_id": clean_media_id})
                req = self._dependencies.url_request(
                    f"https://api.weixin.qq.com/cgi-bin/media/get?{query}",
                    headers={"Accept": "*/*"},
                    method="GET",
                )
                try:
                    with self._dependencies.urlopen(req, timeout=settings.media_http_timeout_seconds) as response:
                        headers_obj = getattr(response, "headers", None)
                        raw_ct = ""
                        if headers_obj is not None:
                            val = headers_obj.get("Content-Type") or headers_obj.get("content-type") or ""
                            if isinstance(val, str):
                                raw_ct = val.strip().lower()
                        raw = response.read(settings.max_image_bytes + 1)
                except (
                    TimeoutError,
                    self._dependencies.url_error,
                    OSError,
                    self._dependencies.http.client.HTTPException,
                ) as exc:
                    if attempt == 0:
                        if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                            self._dependencies.time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
                        continue
                    last_error = f"media_get_{type(exc).__name__}"
                    break
                except Exception as exc:
                    last_error = f"media_get_{type(exc).__name__}"
                    break

                looks_json = (
                    raw_ct.startswith("application/json")
                    or raw_ct.startswith("text/plain")
                    or raw.lstrip()[:1] == b"{"
                )
                if looks_json:
                    if len(raw) > settings.max_upstream_response_bytes:
                        last_error = "media_get_error"
                        break
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        last_error = "media_get_error"
                        break
                    if isinstance(parsed, dict):
                        errcode = parsed.get("errcode")
                        if (
                            type(errcode) is int
                            and errcode in settings.retryable_token_errcodes
                            and attempt == 0
                        ):
                            self.invalidate_if_matches(token)
                            continue
                        last_error = (
                            f"media_get_errcode_{errcode}"
                            if type(errcode) is int
                            else "media_get_error"
                        )
                    else:
                        last_error = "media_get_error"
                    break

                if len(raw) > settings.max_image_bytes:
                    last_error = "media_get_image_too_large"
                    break
                try:
                    self._dependencies.validate_image_bytes(raw, max_bytes=settings.max_image_bytes)
                except MediaValidationError as exc:
                    last_error = f"media_get_{exc}"
                    break
                return bytes(raw)

        if clean_pic_url:
            if self._dependencies.is_allowed_wechat_pic_url(clean_pic_url):
                return self._download_wechat_pic_url(clean_pic_url, retry_transient=retry_pic_url)
            if not last_error:
                last_error = "disallowed_pic_url"

        if creds_missing and not clean_pic_url:
            raise WeChatCredentialsMissingError("WeChat API credentials are unavailable")
        raise WeChatTransportError(last_error or "missing_media_id")

    def upload_image_media(
        self,
        image_bytes: bytes,
        *,
        filename: str = "reply.png",
        mime_type: str = "",
    ) -> dict[str, Any]:
        settings = self._dependencies.settings()
        detected_mime, _ = self._dependencies.validate_image_bytes(
            image_bytes,
            max_bytes=settings.max_image_bytes,
            outbound_wechat_only=True,
        )
        body, content_type = self._dependencies.build_multipart_image_body(
            bytes(image_bytes),
            filename=filename,
            mime_type=detected_mime,
        )
        started_at = self._dependencies.time.monotonic()
        for attempt in range(2):
            token = self._get_access_token()
            query = self._dependencies.urlencode({"access_token": token, "type": "image"})
            req = self._dependencies.url_request(
                f"https://api.weixin.qq.com/cgi-bin/media/upload?{query}",
                data=body,
                headers={
                    "Content-Type": content_type,
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                with self._dependencies.urlopen(req, timeout=settings.media_http_timeout_seconds) as response:
                    raw = response.read(settings.max_upstream_response_bytes + 1)
                if len(raw) > settings.max_upstream_response_bytes:
                    raise ValueError(
                        f"WeChat API response exceeded {settings.max_upstream_response_bytes} bytes"
                    )
                result = json.loads(raw.decode("utf-8"))
                if not isinstance(result, dict):
                    raise ValueError("WeChat API returned a non-object response")
            except (
                TimeoutError,
                self._dependencies.url_error,
                OSError,
                self._dependencies.http.client.HTTPException,
            ) as exc:
                if attempt == 0:
                    if self._TRANSIENT_SEND_RETRY_DELAY_SECONDS > 0:
                        self._dependencies.time.sleep(self._TRANSIENT_SEND_RETRY_DELAY_SECONDS)
                    continue
                raise WeChatTransportError(type(exc).__name__) from None
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None

            raw_errcode = result.get("errcode")
            raw_media_id = result.get("media_id")
            media_id = raw_media_id.strip() if isinstance(raw_media_id, str) else ""
            if raw_errcode is None:
                if not media_id:
                    raise WeChatTransportError("media_upload_incomplete")
                errcode = 0
            else:
                if type(raw_errcode) is not int:
                    raise WeChatTransportError("invalid_errcode")
                errcode = raw_errcode
            if errcode in settings.retryable_token_errcodes and attempt == 0:
                self.invalidate_if_matches(token)
                continue
            if errcode == 0 and not media_id:
                raise WeChatTransportError("media_upload_incomplete")
            return {
                "ok": errcode == 0,
                "media_id": media_id if errcode == 0 else "",
                "errcode": errcode,
                "errmsg": self._dependencies.wechat_delivery_reason(ok=errcode == 0, errcode=errcode),
                "duration_ms": round((self._dependencies.time.monotonic() - started_at) * 1000),
            }
        raise WeChatTransportError("retry_exhausted")

    def _send_custom_message(
        self,
        payload: dict[str, object],
        *,
        started_at: float | None = None,
    ) -> dict[str, Any]:
        settings = self._dependencies.settings()
        t0 = self._dependencies.time.monotonic() if started_at is None else started_at
        for attempt in range(2):
            token = self._get_access_token()
            query = self._dependencies.urlencode({"access_token": token})
            try:
                result = self._dependencies.request_json(
                    f"https://api.weixin.qq.com/cgi-bin/message/custom/send?{query}",
                    payload,
                )
            except Exception as exc:
                raise WeChatTransportError(type(exc).__name__) from None
            errcode = result.get("errcode")
            if type(errcode) is not int:
                raise WeChatTransportError("invalid_errcode")
            if errcode in settings.retryable_token_errcodes and attempt == 0:
                self.invalidate_if_matches(token)
                continue
            return {
                "ok": errcode == 0,
                "errcode": errcode,
                "errmsg": self._dependencies.wechat_delivery_reason(ok=errcode == 0, errcode=errcode),
                "duration_ms": round((self._dependencies.time.monotonic() - t0) * 1000),
                "mode": "direct_https",
            }
        raise WeChatTransportError("retry_exhausted")

    def send_text(self, to_user: str, content: str) -> dict[str, Any]:
        settings = self._dependencies.settings()
        payload: dict[str, object] = {
            "touser": to_user,
            "msgtype": "text",
            "text": {
                "content": self._dependencies.truncate_utf8(content, settings.max_customer_message_bytes)
            },
        }
        return self._send_custom_message(payload)

    def send_image(
        self,
        to_user: str,
        image_bytes: bytes,
        filename: str = "reply.png",
        mime_type: str = "",
        *,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        started_at = self._dependencies.time.monotonic()
        upload = self.upload_image_media(
            image_bytes,
            filename=filename,
            mime_type=mime_type,
        )
        if not upload.get("ok") or not upload.get("media_id"):
            raw_errcode = upload.get("errcode")
            errcode = raw_errcode if type(raw_errcode) is int else None
            return {
                "ok": False,
                "errcode": errcode,
                "errmsg": self._dependencies.wechat_delivery_reason(ok=False, errcode=errcode),
                "duration_ms": upload.get(
                    "duration_ms",
                    round((self._dependencies.time.monotonic() - started_at) * 1000),
                ),
                "mode": "direct_https",
                "wechat_media_id": "",
            }
        if before_send is not None and not before_send():
            return {
                "ok": False,
                "errcode": None,
                "errmsg": "stale_reply_context",
                "duration_ms": round((self._dependencies.time.monotonic() - started_at) * 1000),
                "mode": "direct_https",
                "wechat_media_id": "",
            }
        media_id = str(upload["media_id"])
        payload: dict[str, object] = {
            "touser": to_user,
            "msgtype": "image",
            "image": {"media_id": media_id},
        }
        sent = self._send_custom_message(payload, started_at=started_at)
        sent["wechat_media_id"] = media_id
        return sent
