"""Shared lightweight parsing, URL validation, atomic I/O, UTF-8 bounding, and log-redaction helpers."""

from __future__ import annotations

import errno
import fcntl
import html
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    UnknownHandler,
)

# Try an empty header first so a later Markdown rule cannot consume the body.
FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?:(.*?)\r?\n)??---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

_INNER_THINK_BLOCK_RE = re.compile(r"<think>(?:(?!</?think>).)*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.IGNORECASE | re.DOTALL)
_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

_METADATA_HOSTNAMES = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.tencentyun.com",
        "metadata.aliyun.com",
        "instance-data",
    }
)
_ALIBABA_METADATA_IP = ipaddress.ip_address("100.100.100.200")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_SIIT_NET = ipaddress.IPv6Network("::ffff:0:0:0/96")
_IPV6_UNSPECIFIED = ipaddress.IPv6Address("::")
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")
_DISALLOWED_NETLOC_CHARS = frozenset({"%", "\\", ";"})


class SSRFBlockedError(OSError):
    """Raised at connection time when DNS resolution targets a blocked IP address."""


def _scan_json_dicts_with_spans(text: str) -> list[tuple[dict[str, Any], int, int]]:
    decoder = json.JSONDecoder(strict=False)
    found: list[tuple[dict[str, Any], int, int]] = []
    pos = 0
    length = len(text)
    while pos < length:
        brace = text.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            found.append((obj, brace, end))
            pos = end
        else:
            pos = brace + 1
    return found


def _strip_think_blocks(raw_text: str) -> str:
    cleaned = str(raw_text or "")
    while True:
        updated = _INNER_THINK_BLOCK_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return _UNCLOSED_THINK_RE.sub("", cleaned).strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Robustly extract a JSON object from LLM output (tolerates <think>, fences, prose, control chars, trailing commas)."""
    cleaned = _strip_think_blocks(raw_text)
    if not cleaned:
        raise ValueError("empty LLM output")

    # Fast path: clean JSON object (e.g. native JSON mode).
    try:
        direct = json.loads(cleaned, strict=False)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    # Candidate sources: fenced blocks first (in reverse order), then full cleaned text.
    candidates: list[str] = []
    fenced = [m.group(1).strip() for m in _FENCED_BLOCK_RE.finditer(cleaned) if m.group(1).strip()]
    candidates.extend(reversed(fenced))
    candidates.append(cleaned)

    for candidate in candidates:
        raw_hits = _scan_json_dicts_with_spans(candidate)
        # Preserve exact character offsets so span comparisons stay in one coordinate space.
        repaired = _TRAILING_COMMA_RE.sub(lambda m: " " + m.group(0)[1:], candidate)
        rep_hits = _scan_json_dicts_with_spans(repaired) if repaired != candidate else []
        if raw_hits and rep_hits:
            raw_obj, raw_start, raw_end = raw_hits[-1]
            rep_obj, rep_start, rep_end = rep_hits[-1]
            # Prefer repaired outer dict when a trailing comma forced raw_decode into a nested dict
            # or prevented parsing a later JSON object.
            if rep_start < raw_start or rep_end > raw_end:
                return rep_obj
            return raw_obj
        if raw_hits:
            return raw_hits[-1][0]
        if rep_hits:
            return rep_hits[-1][0]

    raise ValueError("no valid JSON object found")


def env_bool(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable safely."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name: str, default: float) -> float:
    """Parse a strictly positive finite float environment variable with fallback."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def env_int(name: str, default: int) -> int:
    """Parse a non-negative integer environment variable with fallback."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value >= 0 else default


def load_env_map(env_file: Path | None = None) -> dict[str, str]:
    """Merge ``os.environ`` with an optional ``.env`` file without ever logging secrets."""
    merged: dict[str, str] = dict(os.environ)
    if env_file is None:
        return merged

    env_path = Path(env_file)
    if not env_path.is_file():
        raise FileNotFoundError(f"Env file not found: {env_path}")

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        merged[key] = value
    return merged


def parse_allowlist(raw: str) -> frozenset[str]:
    """Parse comma/semicolon/newline-separated identifiers into a stripped set."""
    normalized = raw.replace(";", ",").replace("\n", ",")
    return frozenset(token.strip() for token in normalized.split(",") if token.strip())


def safe_token(value: str, *, allow_colon: bool = False) -> str:
    """Sanitize a short ASCII operational token before writing it to logs."""
    allowed = {"-", "_", "."} | ({":"} if allow_colon else set())
    return "".join(ch for ch in value if ch.isascii() and (ch.isalnum() or ch in allowed))[:64]


def wechat_delivery_reason(*, ok: bool, errcode: int | None) -> str:
    """Describe delivery without copying WeChat's free-form errmsg."""
    if ok:
        return ""
    return "wechat_api_rejected" if errcode not in (None, 0) else "delivery_unconfirmed"



MAX_CUSTOMER_MESSAGE_BYTES = 1800

def truncate_utf8(text: str, byte_limit: int) -> str:
    """Truncate text cleanly at UTF-8 character boundaries within byte_limit."""
    if byte_limit <= 0:
        return ""
    if len(text.encode("utf-8")) <= byte_limit:
        return text
    ellipsis = "…"
    use_ellipsis = byte_limit >= len(ellipsis.encode("utf-8"))
    remaining = byte_limit - len(ellipsis.encode("utf-8")) if use_ellipsis else byte_limit
    prefix: list[str] = []
    for character in text:
        size = len(character.encode("utf-8"))
        if size > remaining:
            break
        prefix.append(character)
        remaining -= size
    return "".join(prefix) + ellipsis if use_ellipsis else "".join(prefix)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    stripped = host.strip("[]")
    try:
        return ipaddress.ip_address(stripped)
    except ValueError:
        # Also catch alternate IPv4 notations such as decimal/hex/octal (e.g. 2130706433, 0x7f000001).
        if stripped and all(ch in "0123456789abcdefABCDEFxX." for ch in stripped):
            try:
                packed = socket.inet_aton(stripped)
                return ipaddress.IPv4Address(packed)
            except OSError:
                return None
        return None


def _is_loopback_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        addr = addr.ipv4_mapped or addr
    return addr.is_loopback


def _check_cleartext_model_host(host: str, *, field_name: str = "base_url") -> None:
    host = host.lower().rstrip(".")
    if host != "localhost":
        addr = _parse_ip_literal(host)
        if addr is None or not _is_loopback_ip(addr):
            raise SSRFBlockedError(f"{field_name} must use HTTPS for non-loopback model endpoints")


def _extract_embedded_ipv4s(addr: ipaddress.IPv6Address) -> tuple[ipaddress.IPv4Address, ...]:
    """Extract IPv4 addresses embedded inside IPv6 transition encodings (NAT64, 6to4, Teredo, SIIT, mapped, compatible)."""
    embedded: list[ipaddress.IPv4Address] = []
    if addr.ipv4_mapped is not None:
        embedded.append(addr.ipv4_mapped)
    if addr.sixtofour is not None:
        embedded.append(addr.sixtofour)
    if addr.teredo is not None:
        embedded.extend(addr.teredo)
    addr_int = int(addr)
    if addr in _NAT64_WELL_KNOWN_NET or addr in _SIIT_NET:
        embedded.append(ipaddress.IPv4Address(addr_int & 0xFFFFFFFF))
    elif addr in _NAT64_LOCAL_NET:
        embedded.append(ipaddress.IPv4Address(addr_int & 0xFFFFFFFF))
        embedded.append(ipaddress.IPv4Address((addr_int >> 32) & 0xFFFFFFFF))
    elif addr_int <= 0xFFFFFFFF and addr not in (_IPV6_UNSPECIFIED, _IPV6_LOOPBACK):
        embedded.append(ipaddress.IPv4Address(addr_int))
    return tuple(dict.fromkeys(embedded))


def _check_ip_ssrf(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    field_name: str,
    allow_private: bool,
) -> None:
    targets: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...] = (
        (addr, *_extract_embedded_ipv4s(addr))
        if isinstance(addr, ipaddress.IPv6Address)
        else (addr,)
    )
    for item in targets:
        # Always block link-local & cloud metadata IPs even when private LAN is enabled.
        if item.is_link_local or item == _ALIBABA_METADATA_IP:
            raise ValueError(f"{field_name} points to a blocked link-local or metadata IP")
        if not allow_private:
            if (
                item.is_loopback
                or item.is_private
                or item.is_unspecified
                or item.is_multicast
                or item.is_reserved
                or (isinstance(item, ipaddress.IPv4Address) and item in _CGNAT_NET)
            ):
                raise ValueError(
                    f"{field_name} must not target loopback or private IP addresses "
                    "(set SUPPORT_ALLOW_PRIVATE_MODEL_URLS=true to allow LAN hosts)"
                )


def _normalize_hostname(host: str, *, field_name: str = "base_url") -> str:
    lower_host = host.strip().lower().rstrip(".")
    if not lower_host:
        raise ValueError(f"{field_name} must include a hostname")
    if ":" in lower_host and not lower_host.startswith("["):
        return lower_host
    if not lower_host.isascii():
        try:
            lower_host = lower_host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError as exc:
            raise ValueError(f"{field_name} contains an invalid hostname") from exc
    if not lower_host:
        raise ValueError(f"{field_name} must include a hostname")
    return lower_host


def _check_host_ssrf(host: str, *, field_name: str, allow_private: bool) -> None:
    lower_host = _normalize_hostname(host, field_name=field_name)

    if lower_host in _METADATA_HOSTNAMES:
        raise ValueError(f"{field_name} points to a blocked cloud metadata host")

    addr = _parse_ip_literal(lower_host)
    if addr is not None:
        _check_ip_ssrf(addr, field_name=field_name, allow_private=allow_private)
        return

    if not allow_private:
        if (
            lower_host == "localhost"
            or lower_host.endswith(".localhost")
            or lower_host.endswith(".local")
            or lower_host.endswith(".internal")
        ):
            raise ValueError(
                f"{field_name} must not target localhost or internal hostnames "
                "(set SUPPORT_ALLOW_PRIVATE_MODEL_URLS=true to allow LAN hosts)"
            )


def validate_http_base_url(
    url: str,
    *,
    field_name: str = "base_url",
    allow_private: bool | None = None,
    strip_trailing_slash: bool = True,
) -> str:
    """Validate a model base URL, requiring HTTPS outside loopback and applying SSRF rules."""
    if not isinstance(url, str):
        raise ValueError(f"{field_name} must be a string")
    raw = url.strip()
    if strip_trailing_slash:
        raw = raw.rstrip("/")
    if not raw:
        raise ValueError(f"{field_name} is required")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError(f"{field_name} must not contain whitespace or control characters")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{field_name} must be a valid http(s) URL")
    if any(ch in parsed.netloc for ch in _DISALLOWED_NETLOC_CHARS):
        raise ValueError(f"{field_name} contains disallowed authority characters")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not contain query or fragment parameters")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"{field_name} must include a valid hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} has an invalid port") from exc

    effective_allow_private = (
        env_bool("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", False)
        if allow_private is None
        else bool(allow_private)
    )
    _check_host_ssrf(hostname, field_name=field_name, allow_private=effective_allow_private)
    if parsed.scheme == "http":
        try:
            _check_cleartext_model_host(hostname, field_name=field_name)
        except SSRFBlockedError as exc:
            raise ValueError(str(exc)) from None
    return raw


def resolve_and_validate_ssrf_ips(
    host: str,
    port: int,
    *,
    field_name: str = "base_url",
    allow_private: bool | None = None,
) -> tuple[str, ...]:
    """Resolve `host` once, verify every resulting IP against SSRF rules, and return pinned IP strings."""
    effective_allow_private = (
        env_bool("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", False)
        if allow_private is None
        else bool(allow_private)
    )
    if any(ch in host for ch in _DISALLOWED_NETLOC_CHARS):
        raise SSRFBlockedError(f"{field_name} contains disallowed host characters")
    try:
        lower_host = _normalize_hostname(host, field_name=field_name)
        _check_host_ssrf(lower_host, field_name=field_name, allow_private=effective_allow_private)
    except ValueError as exc:
        raise SSRFBlockedError(str(exc)) from None

    literal = _parse_ip_literal(lower_host)
    if literal is not None:
        return (str(literal),)

    infos = socket.getaddrinfo(lower_host, port, type=socket.SOCK_STREAM)
    validated: list[str] = []
    seen: set[str] = set()
    for _, _, _, _, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_ip)
            _check_ip_ssrf(addr, field_name=field_name, allow_private=effective_allow_private)
            if lower_host == "localhost" and not _is_loopback_ip(addr):
                raise ValueError(f"{field_name} localhost must resolve only to loopback addresses")
        except ValueError as exc:
            raise SSRFBlockedError(str(exc)) from None
        ip_str = str(addr)
        if ip_str not in seen:
            seen.add(ip_str)
            validated.append(ip_str)
    if not validated:
        raise SSRFBlockedError(f"{field_name} resolved to no usable IP addresses")
    return tuple(validated)


def _connect_pinned_socket(
    host: str,
    port: int,
    *,
    timeout: float | None,
    source_address: tuple[str, int] | None = None,
    allow_private: bool | None = None,
) -> socket.socket:
    ips = resolve_and_validate_ssrf_ips(host, port, allow_private=allow_private)
    last_exc: OSError | None = None
    for ip_str in ips:
        try:
            return socket.create_connection(
                (ip_str, port),
                timeout=timeout,
                source_address=source_address,
            )
        except OSError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


class _NoRedirectHandler(HTTPRedirectHandler):
    """Refuse HTTP 3xx redirects so bearer tokens and SSRF checks cannot be bypassed via redirect."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, "redirect_not_allowed", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _SSRFSafeHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, ssrf_allow_private: bool | None = None, **kwargs: Any) -> None:
        self._ssrf_allow_private = ssrf_allow_private
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        if self._tunnel_host:
            raise SSRFBlockedError("proxy tunneling is not allowed")
        self.sock = _connect_pinned_socket(
            self.host,
            self.port,
            timeout=self.timeout,
            source_address=self.source_address,
            allow_private=self._ssrf_allow_private,
        )


class _SSRFSafeHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, ssrf_allow_private: bool | None = None, **kwargs: Any) -> None:
        self._ssrf_allow_private = ssrf_allow_private
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        if self._tunnel_host:
            raise SSRFBlockedError("proxy tunneling is not allowed")
        sock = _connect_pinned_socket(
            self.host,
            self.port,
            timeout=self.timeout,
            source_address=self.source_address,
            allow_private=self._ssrf_allow_private,
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _SSRFSafeHTTPHandler(HTTPHandler):
    def __init__(self, *, allow_private: bool | None, http_loopback_only: bool) -> None:
        super().__init__()
        self._allow_private = allow_private
        self._http_loopback_only = http_loopback_only

    def http_open(self, req):
        if req.has_proxy() or getattr(req, "_tunnel_host", None):
            raise SSRFBlockedError("proxied requests are not allowed")
        eff = getattr(req, "_ssrf_allow_private", self._allow_private)

        def make_connection(host, **kwargs):
            conn = _SSRFSafeHTTPConnection(host, ssrf_allow_private=eff, **kwargs)
            if self._http_loopback_only:
                _check_cleartext_model_host(conn.host)
            return conn

        return self.do_open(make_connection, req)


class _SSRFSafeHTTPSHandler(HTTPSHandler):
    def __init__(self, *, context: ssl.SSLContext | None = None, allow_private: bool | None = None) -> None:
        super().__init__(context=context)
        self._allow_private = allow_private

    def https_open(self, req):
        if req.has_proxy() or getattr(req, "_tunnel_host", None):
            raise SSRFBlockedError("proxied requests are not allowed")
        eff = getattr(req, "_ssrf_allow_private", self._allow_private)
        return self.do_open(
            lambda host, **kw: _SSRFSafeHTTPSConnection(host, ssrf_allow_private=eff, **kw),
            req,
            context=self._context,
        )


def build_ssrf_safe_opener(
    *,
    no_redirect: bool = True,
    allow_private: bool | None = None,
    http_loopback_only: bool = False,
) -> OpenerDirector:
    """Build a urllib opener that pins DNS-validated IPs, ignores proxies, and allows only http(s)."""
    opener = OpenerDirector()
    for handler in (
        UnknownHandler(),
        HTTPDefaultErrorHandler(),
        HTTPErrorProcessor(),
        _NoRedirectHandler() if no_redirect else HTTPRedirectHandler(),
        _SSRFSafeHTTPHandler(allow_private=allow_private, http_loopback_only=http_loopback_only),
        _SSRFSafeHTTPSHandler(allow_private=allow_private),
    ):
        opener.add_handler(handler)
    return opener


def build_ssrf_safe_httpx_client(
    *,
    timeout: float,
    allow_private: bool | None = None,
) -> Any:
    """Build a non-redirecting model client that enforces HTTPS and pins DNS-validated IPs."""
    import httpcore
    import httpx

    def check_transport(request: httpx.Request) -> None:
        scheme = request.url.scheme
        if scheme == "http":
            _check_cleartext_model_host(request.url.host)
        elif scheme != "https":
            raise SSRFBlockedError("model endpoints must use HTTPS or loopback HTTP")

    class _SSRFSafeSyncBackend(httpcore.SyncBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            ips = resolve_and_validate_ssrf_ips(host, port, allow_private=allow_private)
            last_exc: Exception | None = None
            for ip_str in ips:
                try:
                    return super().connect_tcp(
                        ip_str,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except Exception as exc:
                    last_exc = exc
            assert last_exc is not None
            raise last_exc

    transport = httpx.HTTPTransport()
    pool = getattr(transport, "_pool", None)
    if pool is not None and hasattr(pool, "_network_backend"):
        pool._network_backend = _SSRFSafeSyncBackend()
    return httpx.Client(
        follow_redirects=False,
        timeout=timeout,
        transport=transport,
        trust_env=False,
        event_hooks={"request": [check_transport]},
    )


def normalized_url_origin(url: str) -> tuple[str, str, int]:
    """Return canonical (scheme, lower_ascii_host, effective_port) for comparing base URL origins."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    raw_host = parsed.hostname or ""
    host = _normalize_hostname(raw_host) if raw_host else ""
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


_OPERATION_LOG_LIMIT_BYTES = 8 * 1024 * 1024


@contextmanager
def _open_operation_log(directory_fd: int, name: str) -> Iterator[int]:
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EINVAL, "operation log must be a regular file with one hard link", name)
        os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def _complete_jsonl_size(fd: int) -> int:
    size = os.fstat(fd).st_size
    if not size or os.pread(fd, 1, size - 1) == b"\n":
        return size

    # A killed writer may have left a fragment without the terminating newline.
    end = size
    while end:
        start = max(0, end - 8192)
        newline = os.pread(fd, end - start, start).rfind(b"\n")
        if newline >= 0:
            end = start + newline + 1
            break
        end = start
    os.ftruncate(fd, end)
    return end


def _write_jsonl_line(fd: int, size: int, line: memoryview) -> None:
    try:
        while line:
            written = os.write(fd, line)
            if not written:
                raise OSError(errno.EIO, "operation log write made no progress")
            line = line[written:]
    except BaseException:
        os.ftruncate(fd, size)
        raise


def _append_rotating_jsonl(
    directory_fd: int,
    name: str,
    record: dict[str, Any],
    *,
    already_locked: bool = False,
) -> None:
    line = memoryview((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    if len(line) > _OPERATION_LOG_LIMIT_BYTES:
        raise OSError(errno.EFBIG, "operation log record exceeds size limit", name)

    # The directory inode stays stable across rotations, so every writer locks the same inode.
    if not already_locked:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
    try:
        with _open_operation_log(directory_fd, name) as fd:
            size = _complete_jsonl_size(fd)
            if size + len(line) <= _OPERATION_LOG_LIMIT_BYTES:
                _write_jsonl_line(fd, size, line)
                return

        previous = f"{name}.1"
        try:
            info = os.stat(previous, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(errno.EINVAL, "invalid operation log backup", previous)
        # Stage the first record before replacing either retained log.
        pending = f".{name}.next"
        with _open_operation_log(directory_fd, pending) as fd:
            try:
                os.ftruncate(fd, 0)
                _write_jsonl_line(fd, 0, line)
                os.replace(name, previous, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                os.replace(pending, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            finally:
                try:
                    os.unlink(pending, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
    finally:
        if not already_locked:
            fcntl.flock(directory_fd, fcntl.LOCK_UN)


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
    encoding: str = "utf-8",
) -> Path:
    """Atomically write UTF-8 text via sibling temp file with fchmod, fsync, and os.replace."""
    target = Path(path)
    parent = target.parent
    parent_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed and parent != parent.parent:
        try:
            st = parent.stat()
            if not (st.st_mode & stat.S_ISVTX):
                os.chmod(parent, dir_mode)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    file_obj = None
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        file_obj = os.fdopen(fd, "w", encoding=encoding)
        fd = -1
        file_obj.write(content)
        file_obj.flush()
        os.fsync(file_obj.fileno())
        file_obj.close()
        file_obj = None
        os.replace(tmp_path, target)
    except BaseException:
        if file_obj is not None:
            try:
                file_obj.close()
            except OSError:
                pass
        elif fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


_NOTICE_CLASS_BY_KIND: dict[str, tuple[str, str]] = {
    "error": ("form-notice form-notice--error", "alert"),
    "warn": ("form-notice form-notice--warn", "status"),
    "warning": ("form-notice form-notice--warn", "status"),
    "info": ("form-notice", "status"),
    "success": ("form-notice", "status"),
}


def escape_html(value: object) -> str:
    """Escape text for HTML body and attribute values."""
    return html.escape(str(value), quote=True)


def render_notice_html(
    notice: str,
    notice_kind: str = "info",
    *,
    title: str = "",
    details: Sequence[str] = (),
) -> str:
    """Render a server-side dashboard notice banner paragraph with consistent tone and ARIA role."""
    clean = str(notice or "").strip()
    if not clean:
        return ""
    kind = str(notice_kind or "info").strip().lower()
    css_class, role = _NOTICE_CLASS_BY_KIND.get(kind, ("form-notice", "status"))
    attrs = [f'class="{css_class}"', f'role="{role}"']
    clean_title = str(title or "").strip()
    if clean_title:
        attrs.append(f'data-feedback-title="{escape_html(clean_title)}"')
    clean_details = [str(item).strip() for item in details if str(item or "").strip()]
    if clean_details:
        attrs.append(
            f'data-feedback-details="{escape_html(json.dumps(clean_details, ensure_ascii=False))}"'
        )
    return f'<p {" ".join(attrs)}>{escape_html(clean)}</p>'
