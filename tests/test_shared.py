"""Direct unit tests for support_backend.shared helpers."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support_backend.shared import (
    atomic_write_text,
    env_bool,
    env_float,
    env_int,
    extract_json_object,
    normalized_url_origin,
    safe_errmsg,
    safe_token,
    truncate_utf8,
    validate_http_base_url,
)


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
        self.assertEqual(safe_errmsg("失败 err=500\nline"), "err 500 line")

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
        ]
        for bad in blocked:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    validate_http_base_url(bad)

        # allow_private=True permits LAN/loopback, but NEVER cloud metadata/link-local.
        self.assertEqual(
            validate_http_base_url("http://127.0.0.1:11434/v1/", allow_private=True),
            "http://127.0.0.1:11434/v1",
        )
        for meta in (
            "http://169.254.169.254/latest",
            "http://100.100.100.200/latest",
            "http://metadata.google.internal/",
            "http://[fe80::1]/",
        ):
            with self.subTest(meta=meta):
                with self.assertRaises(ValueError):
                    validate_http_base_url(meta, allow_private=True)

    def test_atomic_write_text_mode_and_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "secret.json"
            atomic_write_text(target, '{"ok": true}\n', mode=0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(list(target.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
