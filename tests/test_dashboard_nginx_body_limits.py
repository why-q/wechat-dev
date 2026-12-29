"""Nginx request-body limits for dashboard upload routes."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path


class DashboardNginxBodyLimitsTests(unittest.TestCase):
    def test_nginx_config_has_52m_librarian_upload_prefixes_and_keeps_dashboard_128k(self):
        conf_path = Path(__file__).resolve().parents[1] / "deploy" / "nginx-wechat-dev-test.conf"
        text = conf_path.read_text(encoding="utf-8")

        def extract_block(location_header: str) -> str:
            pattern = re.compile(
                re.escape(location_header) + r"\s*\{(?P<body>(?:[^{}]|\{[^{}]*\})*)\}",
                re.DOTALL,
            )
            match = pattern.search(text)
            self.assertIsNotNone(match, msg=f"Missing nginx block: {location_header}")
            assert match is not None
            return match.group("body")

        cases_block = extract_block("location ^~ /dashboard/librarian/cases/")
        inbox_block = extract_block("location ^~ /dashboard/librarian/inbox/")
        dashboard_block = extract_block("location ^~ /dashboard/")
        upload_blocks = (
            extract_block("location = /dashboard/admin/history/restore"),
            extract_block("location = /dashboard/admin/rag/upload"),
            cases_block,
            inbox_block,
            extract_block("location = /dashboard/staff-feedback/submit"),
        )
        self.assertIn('limit_conn_zone $wechat_upload_key zone=wechat_uploads:1m;', text)
        self.assertIn('~^(GET|HEAD):0?:$ "";', text)
        for block in upload_blocks:
            self.assertIn("limit_conn wechat_uploads 4;", block)
            self.assertIn("limit_conn_status 429;", block)
        self.assertIn("limit_conn wechat_feedback 2;", upload_blocks[-1])

        for name, block in (("cases", cases_block), ("inbox", inbox_block)):
            with self.subTest(block=name):
                self.assertIn("client_max_body_size 52m;", block)
                self.assertIn("proxy_read_timeout 60s;", block)
                self.assertIn("proxy_send_timeout 60s;", block)
                self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", block)
                self.assertIn("proxy_pass http://127.0.0.1:8090;", block)
                self.assertIn("proxy_set_header Host $host;", block)
                self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", block)
                self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", block)

        self.assertIn("client_max_body_size 128k;", dashboard_block)
        self.assertNotIn("limit_conn wechat_uploads", dashboard_block)
        self.assertLess(
            text.index("location ^~ /dashboard/librarian/cases/"),
            text.index("location ^~ /dashboard/ {"),
        )
        self.assertLess(
            text.index("location ^~ /dashboard/librarian/inbox/"),
            text.index("location ^~ /dashboard/ {"),
        )

    def test_nginx_config_overrides_all_oversized_dashboard_post_routes(self):
        repo_root = Path(__file__).resolve().parents[1]
        conf_text = (repo_root / "deploy" / "nginx-wechat-dev-test.conf").read_text(encoding="utf-8")
        dash_paths = sorted((repo_root / "support_backend").glob("dashboard*.py"))
        dash_trees = [ast.parse(path.read_text(encoding="utf-8")) for path in dash_paths]

        def parse_nginx_size(raw: str) -> int:
            m = re.fullmatch(r"(\d+)([kmg]?)", raw.strip().lower())
            self.assertIsNotNone(m, msg=f"Invalid nginx size: {raw}")
            assert m is not None
            unit = {"": 1, "k": 1024, "m": 1024 * 1024, "g": 1024 * 1024 * 1024}[m.group(2)]
            return int(m.group(1)) * unit

        location_blocks: list[tuple[str, str, str, int, int]] = []
        block_re = re.compile(
            r"location\s+(=|\^~)\s+(\S+)\s*\{((?:[^{}]|\{[^{}]*\})*)\}",
            re.DOTALL,
        )
        for m in block_re.finditer(conf_text):
            mod, path, body = m.group(1), m.group(2), m.group(3)
            size_m = re.search(r"client_max_body_size\s+([^;\s]+)\s*;", body)
            size_bytes = parse_nginx_size(size_m.group(1)) if size_m else 1024 * 1024
            location_blocks.append((mod, path, body, size_bytes, m.start()))

        fallback_blocks = [b for b in location_blocks if b[0] == "^~" and b[1] == "/dashboard/"]
        self.assertEqual(len(fallback_blocks), 1)
        fallback_pos = fallback_blocks[0][4]
        fallback_cap = fallback_blocks[0][3]
        self.assertEqual(fallback_cap, 128 * 1024)

        constants: dict[str, int] = {}

        def eval_int(node: ast.AST) -> int | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, int):
                return int(node.value)
            if isinstance(node, ast.Name):
                return constants.get(node.id)
            if isinstance(node, ast.BinOp):
                left = eval_int(node.left)
                right = eval_int(node.right)
                if left is None or right is None:
                    return None
                if isinstance(node.op, ast.Mult):
                    return left * right
                if isinstance(node.op, ast.Add):
                    return left + right
                if isinstance(node.op, ast.Sub):
                    return left - right
            return None

        for stmt in (stmt for tree in dash_trees for stmt in tree.body):
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                val = eval_int(stmt.value)
                if val is not None:
                    constants[stmt.targets[0].id] = val

        expected_rag_caps = {
            "/dashboard/admin/rag/upload": 4 * 1024 * 1024,
            "/dashboard/admin/rag/staged/edit": 2 * 1024 * 1024,
            "/dashboard/admin/rag/corpus/edit": 2 * 1024 * 1024,
            "/dashboard/admin/rag/presets/edit": 256 * 1024,
            "/dashboard/admin/rag/templates/edit": 256 * 1024,
            "/dashboard/admin/rag/filters/edit": 256 * 1024,
            "/dashboard/admin/rag/filters/test": 256 * 1024,
            "/dashboard/admin/rag/prompts/edit": 256 * 1024,
            "/dashboard/admin/rag/policies/edit": 256 * 1024,
        }
        discovered_oversized: dict[str, int] = {}

        for node in (node for tree in dash_trees for node in ast.walk(tree)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            route_path: str | None = None
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id == "router"
                    and dec.func.attr == "post"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    route_path = dec.args[0].value
                    break
            if not route_path or not route_path.startswith("/dashboard/"):
                continue

            max_cap = 0
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and (
                    isinstance(sub.func, ast.Name)
                    or (
                        isinstance(sub.func, ast.Attribute)
                        and isinstance(sub.func.value, ast.Name)
                        and sub.func.value.id == "compat_dashboard"
                    )
                ):
                    fn = sub.func.id if isinstance(sub.func, ast.Name) else sub.func.attr
                    if fn in {"_read_form", "_read_form_multidict", "_read_multipart_uploads"}:
                        default_name = {
                            "_read_form": "_MAX_FORM_BYTES",
                            "_read_form_multidict": "_MAX_RICH_FORM_BYTES",
                            "_read_multipart_uploads": "_MAX_UPLOAD_REQUEST_BYTES",
                        }[fn]
                        cap = constants[default_name]
                        for kw in sub.keywords:
                            if kw.arg == "max_bytes":
                                evaluated = eval_int(kw.value)
                                if evaluated is not None:
                                    cap = evaluated
                        max_cap = max(max_cap, cap)
                    elif fn == "_parse_librarian_reply_submission":
                        max_cap = max(max_cap, constants["_MAX_REPLY_MULTIPART_BYTES"])
                elif (
                    isinstance(sub, ast.Compare)
                    and isinstance(sub.left, ast.BinOp)
                    and isinstance(sub.left.op, ast.Add)
                    and len(sub.ops) == 1
                    and isinstance(sub.ops[0], ast.Gt)
                    and len(sub.comparators) == 1
                ):
                    evaluated = eval_int(sub.comparators[0])
                    if evaluated is not None:
                        max_cap = max(max_cap, evaluated)

            if max_cap > fallback_cap:
                discovered_oversized[route_path] = max_cap

        for route_path, expected_cap in expected_rag_caps.items():
            self.assertEqual(
                discovered_oversized.get(route_path),
                expected_cap,
                msg=f"Unexpected backend cap for {route_path}",
            )

        for route_path, backend_cap in sorted(discovered_oversized.items()):
            with self.subTest(route=route_path, backend_cap=backend_cap):
                exact_matches = [b for b in location_blocks if b[0] == "=" and b[1] == route_path]
                if exact_matches:
                    matched = exact_matches[0]
                else:
                    prefix_matches = [
                        b
                        for b in location_blocks
                        if b[0] == "^~"
                        and b[1] != "/dashboard/"
                        and route_path.startswith(b[1])
                    ]
                    self.assertTrue(
                        prefix_matches,
                        msg=f"No nginx location override before /dashboard/ for {route_path} ({backend_cap} B)",
                    )
                    matched = max(prefix_matches, key=lambda b: len(b[1]))

                self.assertLess(matched[4], fallback_pos, msg=f"Nginx block for {route_path} must precede /dashboard/")
                self.assertGreaterEqual(
                    matched[3],
                    backend_cap,
                    msg=f"Nginx client_max_body_size ({matched[3]}) < backend cap ({backend_cap}) for {route_path}",
                )
                self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", matched[2])
                self.assertIn("proxy_pass http://127.0.0.1:8090;", matched[2])
                self.assertIn("proxy_set_header Host $host;", matched[2])
                self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", matched[2])
                self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", matched[2])
