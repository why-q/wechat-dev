"""Direct unit tests for support_backend.shared helpers."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import errno
import json
import multiprocessing
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support_backend.knowledge_corpus import _open_corpus_directory
from support_backend.shared import (
    SSRFBlockedError,
    _append_rotating_jsonl,
    atomic_write_text,
    build_ssrf_safe_httpx_client,
    build_ssrf_safe_opener,
    env_bool,
    env_float,
    env_int,
    escape_html,
    extract_json_object,
    normalized_url_origin,
    resolve_and_validate_ssrf_ips,
    safe_token,
    truncate_utf8,
    validate_http_base_url,
)
from frontend.dashboard_controls import render_notice_html


def _append_concurrent_operation_records(directory: Path, worker: int) -> None:
    with _open_corpus_directory(directory) as fd, patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", 2048):
        for number in range(24):
            _append_rotating_jsonl(fd, "operations.jsonl", {"id": f"{worker}:{number}"})


class RotatingOperationLogTests(unittest.TestCase):
    def test_byte_limit_and_single_backup(self) -> None:
        limit = 8 * 1024 * 1024
        with tempfile.TemporaryDirectory() as tmp, _open_corpus_directory(Path(tmp)) as fd:
            log = Path(tmp) / "operations.jsonl"
            backup = log.with_suffix(".jsonl.1")
            record = {"id": 1, "text": "界" * ((limit - 19) // 3) + "x" * ((limit - 19) % 3)}

            _append_rotating_jsonl(fd, log.name, record)
            self.assertEqual(log.stat().st_size, limit)
            self.assertFalse(backup.exists())
            with self.assertRaises(OSError) as error:
                _append_rotating_jsonl(fd, log.name, {**record, "text": record["text"] + "x"})
            self.assertEqual(error.exception.errno, errno.EFBIG)
            self.assertEqual(log.stat().st_size, limit)
            self.assertFalse(backup.exists())

            record["id"] = 2
            _append_rotating_jsonl(fd, log.name, record)
            self.assertEqual(json.loads(backup.read_bytes())["id"], 1)
            _append_rotating_jsonl(fd, log.name, {"id": 3})
            self.assertEqual(json.loads(backup.read_bytes())["id"], 2)
            self.assertEqual(json.loads(log.read_bytes()), {"id": 3})
            self.assertEqual({p.name for p in Path(tmp).iterdir()}, {log.name, backup.name})
            self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (log, backup)], [0o600, 0o600])

    def test_legacy_oversized_log_is_archived_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _open_corpus_directory(Path(tmp)) as fd:
            log = Path(tmp) / "operations.jsonl"
            old = b'{"id":1}\n' * 3
            log.write_bytes(old)
            with patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", 20):
                _append_rotating_jsonl(fd, log.name, {"id": 2})
            self.assertEqual(log.with_suffix(".jsonl.1").read_bytes(), old)
            self.assertEqual(json.loads(log.read_bytes()), {"id": 2})

    def test_concurrent_processes_keep_every_record_across_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            log = directory / "operations.jsonl"
            seed = b'{"id":"' + b"x" * (2048 - 10) + b'"}\n'
            log.write_bytes(seed)
            with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
                for future in [pool.submit(_append_concurrent_operation_records, directory, i) for i in range(4)]:
                    future.result(timeout=10)
            self.assertEqual(log.with_suffix(".jsonl.1").read_bytes(), seed)
            records = [json.loads(line)["id"] for line in log.read_bytes().splitlines()]
            self.assertCountEqual(records, [f"{worker}:{number}" for worker in range(4) for number in range(24)])

    def test_short_writes_retry_and_failed_appends_restore_complete_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _open_corpus_directory(Path(tmp)) as fd:
            log = Path(tmp) / "operations.jsonl"
            log.write_bytes(b'{"id":1}\n{"interrupted":')
            write = os.write

            def write_part(target_fd, data):
                return write(target_fd, data[:3])

            with patch("support_backend.shared.os.write", side_effect=write_part):
                _append_rotating_jsonl(fd, log.name, {"id": 2})
            before = b'{"id":1}\n{"id":2}\n'
            self.assertEqual(log.read_bytes(), before)

            first_write = True

            def write_then_fail(target_fd, data):
                nonlocal first_write
                if first_write:
                    first_write = False
                    return write_part(target_fd, data)
                raise OSError(errno.ENOSPC, "disk full")

            with patch("support_backend.shared.os.write", side_effect=write_then_fail), self.assertRaises(OSError) as error:
                _append_rotating_jsonl(fd, log.name, {"id": 3})
            self.assertEqual(error.exception.errno, errno.ENOSPC)
            self.assertEqual(log.read_bytes(), before)

    def test_failed_write_during_rollover_preserves_both_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _open_corpus_directory(Path(tmp)) as fd:
            directory = Path(tmp)
            log = directory / "operations.jsonl"
            backup = log.with_suffix(".jsonl.1")
            before = b'{"id":2}\n'
            previous = b'{"id":1}\n'
            log.write_bytes(before)
            backup.write_bytes(previous)
            with patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", len(before)):
                with patch("support_backend.shared.os.write", side_effect=OSError(errno.ENOSPC, "disk full")):
                    with self.assertRaises(OSError) as error:
                        _append_rotating_jsonl(fd, log.name, {"id": 3})
                self.assertEqual(error.exception.errno, errno.ENOSPC)
                self.assertEqual(log.read_bytes(), before)
                self.assertEqual(backup.read_bytes(), previous)
                self.assertEqual({p.name for p in directory.iterdir()}, {log.name, backup.name})

                _append_rotating_jsonl(fd, log.name, {"id": 3})
            self.assertEqual(json.loads(log.read_bytes()), {"id": 3})
            self.assertEqual(backup.read_bytes(), before)

    def test_refuses_linked_log_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "logs"
            directory.mkdir()
            target = root / "target"
            target.write_bytes(b"protected\n")
            log = directory / "operations.jsonl"
            backup = log.with_suffix(".jsonl.1")
            with _open_corpus_directory(directory) as fd:
                for link in (log.symlink_to, log.hardlink_to):
                    link(target)
                    with self.assertRaises(OSError):
                        _append_rotating_jsonl(fd, log.name, {"id": 1})
                    log.unlink()
                _append_rotating_jsonl(fd, log.name, {"id": 1})
                backup.symlink_to(target)
                with patch("support_backend.shared._OPERATION_LOG_LIMIT_BYTES", log.stat().st_size):
                    with self.assertRaises(OSError):
                        _append_rotating_jsonl(fd, log.name, {"id": 2})
                self.assertEqual(json.loads(log.read_bytes()), {"id": 1})
                self.assertTrue(backup.is_symlink())
            self.assertEqual(target.read_bytes(), b"protected\n")


class SharedHelpersTests(unittest.TestCase):
    def test_extract_json_object_nested_dict_with_trailing_comma(self) -> None:
        raw = '{"route": "preset", "meta": {"a": 1}, "reason": "ok",}'
        parsed = extract_json_object(raw)
        self.assertEqual(parsed, {"route": "preset", "meta": {"a": 1}, "reason": "ok"})

    def test_extract_json_object_ignores_unclosed_think_block(self) -> None:
        with self.assertRaises(ValueError):
            extract_json_object('<think>scratchpad {"route": "wrong"}')

        mixed = '<think>plan</think> {"route": "ok"} <think>tail {"route": "bad"}'
        self.assertEqual(extract_json_object(mixed), {"route": "ok"})

    def test_extract_json_object_preserves_offsets_and_nested_think(self) -> None:
        # Must not corrupt valid JSON string values when earlier prose had trailing comma.
        raw_prose = 'Avoid [foo, ] -> {"route": "preset", "reason": "contains {a, }"}'
        self.assertEqual(
            extract_json_object(raw_prose),
            {"route": "preset", "reason": "contains {a, }"},
        )
        # Must select the later repaired object even when earlier valid object had commas.
        two_objs = '{"first": "note ,                 }"} {"second": 1,}'
        self.assertEqual(extract_json_object(two_objs), {"second": 1})
        # Nested <think> must be fully stripped.
        with self.assertRaises(ValueError):
            extract_json_object('<think>outer <think>inner</think> scratchpad {"route": "wrong"}</think>')

    def test_env_float_rejects_inf_and_nan(self) -> None:
        with patch.dict(os.environ, {"TEST_F": "inf"}):
            self.assertEqual(env_float("TEST_F", 3.5), 3.5)
        with patch.dict(os.environ, {"TEST_F": "nan"}):
            self.assertEqual(env_float("TEST_F", 3.5), 3.5)
        with patch.dict(os.environ, {"TEST_F": "-2"}):
            self.assertEqual(env_float("TEST_F", 3.5), 3.5)
        with patch.dict(os.environ, {"TEST_F": "4.25"}):
            self.assertEqual(env_float("TEST_F", 3.5), 4.25)

    def test_env_bool_and_int(self) -> None:
        with patch.dict(os.environ, {"TEST_B": "YES", "TEST_I": "0"}):
            self.assertTrue(env_bool("TEST_B", False))
            self.assertEqual(env_int("TEST_I", 5), 0)
        with patch.dict(os.environ, {"TEST_I": "-1"}):
            self.assertEqual(env_int("TEST_I", 5), 5)

    def test_safe_token_strips_non_ascii(self) -> None:
        self.assertEqual(safe_token("张三_openid测试-123"), "_openid-123")
        self.assertEqual(safe_token("err:400", allow_colon=True), "err:400")

    def test_truncate_utf8_small_limits(self) -> None:
        self.assertEqual(truncate_utf8("abc", 2), "ab")
        self.assertEqual(truncate_utf8("abc", 3), "abc")
        self.assertEqual(truncate_utf8("abcd", 3), "…")
        self.assertEqual(truncate_utf8("abcde", 4), "a…")
        self.assertEqual(truncate_utf8("图书馆", 5), "…")
        self.assertEqual(truncate_utf8("图书馆", 6), "图…")

    def test_validate_http_base_url_blocks_ssrf_metadata_and_at_bypass(self) -> None:
        self.assertEqual(
            validate_http_base_url("https://api.example.com/v1/"),
            "https://api.example.com/v1",
        )
        self.assertEqual(
            normalized_url_origin("https://API.Example.com/v1"),
            ("https", "api.example.com", 443),
        )
        blocked = [
            "ftp://api.example.com/v1",
            "https://@api.example.com/v1",
            "https://user:pass@api.example.com/v1",
            "https://api.example.com:badport/v1",
            "https://api.example.com/v1 bad",
            "http://169.254.169.254/latest/meta-data",
            "http://100.100.100.200/latest/meta-data",
            "http://metadata.tencentyun.com/latest",
            "http://127.0.0.1:8000/v1",
            "http://[::ffff:127.0.0.1]:8000/v1",
            "http://localhost:11434/v1",
            "http://10.0.0.5/v1",
            "http://192.168.1.10/v1",
            "http://2130706433/v1",
            "http://169\u3002254\u3002169\u3002254/latest",
            "http://100\u3002100\u3002100\u3002200/latest",
            "http://127\u30020\u30020\u30021:8090/v1",
            "http://metadata\u3002tencentyun\u3002com/latest",
            "https://api.example.com/v1?secret=1",
            "https://api.example.com/v1#frag",
        ]
        for bad in blocked:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    validate_http_base_url(bad)

        self.assertEqual(
            validate_http_base_url("https://192.168.1.10/v1", allow_private=True),
            "https://192.168.1.10/v1",
        )
        for host in ("localhost", "127.0.0.1", "[::1]", "[::ffff:127.0.0.1]"):
            url = f"http://{host}:11434/v1"
            with self.subTest(url=url):
                self.assertEqual(validate_http_base_url(f"{url}/", allow_private=True), url)
        # The private-address opt-in never permits metadata or link-local addresses.
        for meta in (
            "http://169.254.169.254/latest",
            "http://169\u3002254\u3002169\u3002254/latest",
            "http://100.100.100.200/latest",
            "http://100\u3002100\u3002100\u3002200/latest",
            "http://metadata.google.internal/",
            "http://metadata\u3002tencentyun\u3002com/latest",
            "http://[fe80::1]/",
            "http://127.0.0.%31:8090/v1",
            "http://169.254.169.%32%35%34/v1",
            "http://100.100.100.%32%30%30/v1",
            "http://%6c%6f%63%61%6c%68%6f%73%74:8090/v1",
            "http://user%3apass%40127.0.0.1/v1",
            "http://[64:ff9b::169.254.169.254]/v1",
            "http://[64:ff9b:1::169.254.169.254]/v1",
            "http://[2002:a9fe:a9fe::]/v1",
            "http://[::ffff:0:169.254.169.254]/v1",
            "http://[::169.254.169.254]/v1",
            "http://[2001:0000:4136:e378:8000:63bf:5601:5601]/v1",
        ):
            with self.subTest(meta=meta):
                with self.assertRaises(ValueError):
                    validate_http_base_url(meta, allow_private=True)

    def test_model_transports_require_https_for_non_loopback_http(self) -> None:
        from urllib.request import Request as URLRequest

        opener = build_ssrf_safe_opener(allow_private=True, http_loopback_only=True)
        with (
            build_ssrf_safe_httpx_client(timeout=1.0, allow_private=True) as client,
            patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")),
            patch("socket.create_connection", side_effect=AssertionError("unexpected TCP connection")),
        ):
            for host in ("api.example.com", "192.168.1.10", "localhost.example.com"):
                url = f"http://{host}/v1"
                with self.subTest(url=url):
                    with self.assertRaisesRegex(ValueError, "must use HTTPS"):
                        validate_http_base_url(url, allow_private=True)
                    with self.assertRaisesRegex(SSRFBlockedError, "must use HTTPS"):
                        opener.open(URLRequest(url), timeout=1.0)
                    with self.assertRaisesRegex(SSRFBlockedError, "must use HTTPS"):
                        client.get(url)
            with self.assertRaisesRegex(SSRFBlockedError, "must use HTTPS"):
                client.get("ws://api.example.com/v1")

    def test_dns_ssrf_validation_and_pinned_transports(self) -> None:
        import socket
        from urllib.error import URLError
        from urllib.request import Request as URLRequest

        fake_loopback = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        fake_meta = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        fake_public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        with patch("support_backend.shared.socket.getaddrinfo", return_value=fake_loopback):
            with self.assertRaises(SSRFBlockedError):
                resolve_and_validate_ssrf_ips("127.0.0.1.nip.io", 443, allow_private=False)
            self.assertEqual(
                resolve_and_validate_ssrf_ips("127.0.0.1.nip.io", 443, allow_private=True),
                ("127.0.0.1",),
            )

        with patch("support_backend.shared.socket.getaddrinfo", return_value=fake_meta):
            with self.assertRaises(SSRFBlockedError):
                resolve_and_validate_ssrf_ips("169.254.169.254.nip.io", 443, allow_private=True)

        with patch("support_backend.shared.socket.getaddrinfo", return_value=fake_public):
            self.assertEqual(
                resolve_and_validate_ssrf_ips("api.example.com", 443, allow_private=False),
                ("93.184.216.34",),
            )
            with self.assertRaisesRegex(SSRFBlockedError, "localhost must resolve only to loopback"):
                resolve_and_validate_ssrf_ips("localhost", 80, allow_private=True)

        # urllib opener blocks DNS resolving to private/metadata IPs at connect time
        opener = build_ssrf_safe_opener(allow_private=False)
        with patch("support_backend.shared.socket.getaddrinfo", return_value=fake_loopback):
            with self.assertRaises((SSRFBlockedError, URLError)):
                opener.open(URLRequest("http://rebind.example/v1"), timeout=1.0)

        # httpx client blocks DNS resolving to private/metadata IPs at connect time
        with patch("support_backend.shared.socket.getaddrinfo", return_value=fake_meta):
            with build_ssrf_safe_httpx_client(timeout=1.0, allow_private=True) as client:
                with self.assertRaises(Exception) as ctx:
                    client.get("https://meta.example/v1")
                self.assertTrue(
                    isinstance(ctx.exception, SSRFBlockedError)
                    or "metadata" in str(ctx.exception).lower()
                    or "blocked" in str(ctx.exception).lower()
                )

    def test_ssrf_opener_ignores_env_proxies_blocks_non_http_and_tunnels(self) -> None:
        import socket
        from urllib.error import URLError
        from urllib.request import (
            DataHandler,
            FTPHandler,
            FileHandler,
            HTTPRedirectHandler,
            ProxyHandler,
            Request as URLRequest,
        )
        from support_backend.shared import (
            _NoRedirectHandler,
            _SSRFSafeHTTPConnection,
            _SSRFSafeHTTPSConnection,
        )

        disallowed_handlers = (ProxyHandler, FileHandler, FTPHandler, DataHandler)
        public_proxy_env = {
            "HTTP_PROXY": "http://93.184.216.34:8080",
            "HTTPS_PROXY": "http://93.184.216.34:8080",
            "http_proxy": "http://93.184.216.34:8080",
            "https_proxy": "http://93.184.216.34:8080",
            "ALL_PROXY": "http://93.184.216.34:8080",
        }

        with patch.dict(os.environ, public_proxy_env):
            opener = build_ssrf_safe_opener(allow_private=False)
            handler_types = tuple(type(h) for h in opener.handlers)
            for forbidden in disallowed_handlers:
                self.assertNotIn(forbidden, handler_types)
            self.assertIn(_NoRedirectHandler, handler_types)

            redirect_opener = build_ssrf_safe_opener(no_redirect=False, allow_private=False)
            redirect_types = tuple(type(h) for h in redirect_opener.handlers)
            for forbidden in disallowed_handlers:
                self.assertNotIn(forbidden, redirect_types)
            self.assertIn(HTTPRedirectHandler, redirect_types)
            self.assertNotIn(_NoRedirectHandler, redirect_types)

            # Public proxy env must NOT bypass metadata IP SSRF blocking for HTTP or HTTPS.
            with patch("support_backend.shared.socket.create_connection") as mock_connect:
                for meta_url in (
                    "http://169.254.169.254/latest/meta-data/",
                    "https://169.254.169.254/latest/meta-data/",
                ):
                    with self.subTest(url=meta_url):
                        with self.assertRaises((SSRFBlockedError, URLError)) as ctx:
                            opener.open(URLRequest(meta_url), timeout=1.0)
                        exc = ctx.exception
                        self.assertTrue(
                            isinstance(exc, SSRFBlockedError)
                            or isinstance(getattr(exc, "reason", None), SSRFBlockedError)
                        )
                mock_connect.assert_not_called()

            # Non-HTTP(S) schemes must be rejected.
            for bad_scheme in (
                "file:///dev/null",
                "ftp://example.com/resource",
                "data:text/plain,hello",
            ):
                with self.subTest(url=bad_scheme):
                    with self.assertRaises(URLError):
                        opener.open(URLRequest(bad_scheme), timeout=1.0)

            # Manual set_proxy / set_tunnel must be rejected before any TCP connect.
            with patch("support_backend.shared.socket.create_connection") as mock_connect:
                http_req = URLRequest("http://169.254.169.254/latest/meta-data/")
                http_req.set_proxy("93.184.216.34:8080", "http")
                with self.assertRaises(SSRFBlockedError):
                    opener.open(http_req, timeout=1.0)

                https_req = URLRequest("https://169.254.169.254/latest/meta-data/")
                https_req.set_proxy("93.184.216.34:8080", "https")
                with self.assertRaises(SSRFBlockedError):
                    opener.open(https_req, timeout=1.0)

                for conn_cls in (_SSRFSafeHTTPConnection, _SSRFSafeHTTPSConnection):
                    conn = conn_cls("93.184.216.34", 8080, ssrf_allow_private=False)
                    conn.set_tunnel("169.254.169.254", 80)
                    with self.assertRaises(SSRFBlockedError):
                        conn.connect()
                mock_connect.assert_not_called()

            # httpx client explicitly disables trust_env and ignores proxy env vars.
            with build_ssrf_safe_httpx_client(timeout=1.0, allow_private=False) as client:
                self.assertFalse(client.trust_env)
                self.assertEqual(client._mounts, {})
                with self.assertRaises(SSRFBlockedError):
                    client.get("https://169.254.169.254/latest/meta-data/")

        # Loopback proxy env must NOT hijack public URLs into 127.0.0.1 SSRFBlockedError.
        loopback_proxy_env = {
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "http_proxy": "http://127.0.0.1:7890",
            "https_proxy": "http://127.0.0.1:7890",
        }
        with patch.dict(os.environ, loopback_proxy_env):
            opener = build_ssrf_safe_opener(allow_private=False)
            attempted: list[tuple[str, int]] = []

            def _fake_getaddrinfo(host: str, port: int, *args, **kwargs):
                self.assertEqual(host, "api.example.com")
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

            def _fake_connect(addr: tuple[str, int], timeout=None, source_address=None):
                attempted.append(addr)
                raise OSError("sentinel_direct_connect")

            with (
                patch("support_backend.shared.socket.getaddrinfo", side_effect=_fake_getaddrinfo),
                patch("support_backend.shared.socket.create_connection", side_effect=_fake_connect),
            ):
                for public_url, expected_port in (
                    ("http://api.example.com/v1", 80),
                    ("https://api.example.com/v1", 443),
                ):
                    attempted.clear()
                    with self.subTest(url=public_url):
                        with self.assertRaises(URLError) as ctx:
                            opener.open(URLRequest(public_url), timeout=1.0)
                        self.assertNotIsInstance(ctx.exception.reason, SSRFBlockedError)
                        self.assertIn("sentinel_direct_connect", str(ctx.exception.reason))
                        self.assertEqual(attempted, [("93.184.216.34", expected_port)])

    def test_atomic_write_text_mode_and_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "secret.json"
            atomic_write_text(target, '{"ok": true}\n', mode=0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

            # Pre-existing parent directory must keep its original permissions (e.g. 0o755 or /tmp 0o1777).
            existing = Path(tmp) / "shared_dir"
            existing.mkdir(mode=0o755)
            os.chmod(existing, 0o755)
            atomic_write_text(existing / "out.json", '{"a": 1}\n', mode=0o600, dir_mode=0o700)
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o755)

    def test_escape_html_and_render_notice_html(self) -> None:
        self.assertEqual(escape_html('<a "x">'), "&lt;a &quot;x&quot;&gt;")
        self.assertEqual(render_notice_html("   "), "")
        self.assertEqual(
            render_notice_html("保存成功", "success"),
            '<p class="form-notice" role="status">保存成功</p>',
        )
        self.assertEqual(
            render_notice_html("<script>", "error"),
            '<p class="form-notice form-notice--error" role="alert">&lt;script&gt;</p>',
        )
        self.assertEqual(
            render_notice_html("注意", "warn"),
            '<p class="form-notice form-notice--warn" role="status">注意</p>',
        )
        rich = render_notice_html(
            "发布被驳回",
            "error",
            title='AI "终审" <未通过>',
            details=("理由 1：<script>x</script>", "  ", "修改建议：补充说明"),
        )
        self.assertIn('class="form-notice form-notice--error" role="alert"', rich)
        self.assertIn('data-feedback-title="AI &quot;终审&quot; &lt;未通过&gt;"', rich)
        self.assertIn("data-feedback-details=", rich)
        self.assertNotIn("<script>", rich)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", rich)

    def test_package_lazy_exports_and_all_completeness(self) -> None:
        import subprocess
        import sys

        import support_backend

        for name in (
            "DEFAULT_AUTO_CLOSE_REPLIED_SECONDS",
            "DEFAULT_CASE_RELATION_MIN_CONFIDENCE",
            "DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS",
            "evaluate_and_generate_preset_proposal",
            "is_reader_closing_ack",
        ):
            self.assertIn(name, support_backend.__all__)
            self.assertIsNotNone(getattr(support_backend, name))

        # Importing stdlib-only support_backend.shared must not eagerly import bs4/yaml.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, support_backend.shared; assert 'bs4' not in sys.modules and 'yaml' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)


if __name__ == "__main__":
    unittest.main()
