import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

DEMO = Path(__file__).resolve().parents[1] / "docs" / "dashboard-demo"


class DashboardDemoTests(unittest.TestCase):
    def test_render_rejects_error_responses_before_writing_html(self) -> None:
        script = DEMO / "render_snapshots.py"
        spec = importlib.util.spec_from_file_location("render_snapshots", script)
        render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render)

        for status in (303, 404, 500):
            with self.subTest(status=status), TemporaryDirectory() as tmp:
                out = Path(tmp)
                stale = out / "librarian-cases.html"
                stale.write_text("old page", encoding="utf-8")
                router = APIRouter()

                @router.get("/{target:path}")
                def page(target: str, view: str = ""):
                    if view == "cases":
                        return HTMLResponse("error page", status_code=status)
                    return HTMLResponse(f"<h1>{target}</h1>")

                with (
                    patch.object(render, "create_dashboard_router", return_value=router),
                    patch.object(sys, "argv", [str(script), tmp]),
                    self.assertRaisesRegex(RuntimeError, rf"{status}.*librarian\?view=cases"),
                ):
                    render.main()

                self.assertEqual((out / "librarian.html").read_text(encoding="utf-8"), "<h1>dashboard/librarian</h1>")
                self.assertFalse(stale.exists())

    def set_up_screenshots(self) -> tuple[Path, Path, Path]:
        root = Path(self.enterContext(TemporaryDirectory()))
        snapshots = root / "snapshots with spaces"
        snapshots.mkdir()
        chrome = root / ".cache/ms-playwright/chromium_headless_shell-1/test/chrome-headless-shell"
        chrome.parent.mkdir(parents=True)
        return root, snapshots, chrome

    def shoot(self, root: Path, snapshots: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(DEMO / "shoot.sh"), str(snapshots), "1440", "900", "-demo"],
            capture_output=True,
            env={**os.environ, "HOME": str(root)},
            text=True,
            timeout=5,
        )

    def test_shoot_fails_when_chrome_fails_or_produces_no_image(self) -> None:
        for command in ('printf partial > "$output"; exit 7', 'exit 0'):
            with self.subTest(command=command):
                root, snapshots, chrome = self.set_up_screenshots()
                for name in ("first", "second"):
                    (snapshots / f"{name}.html").touch()
                stale = snapshots / "second-demo.png"
                stale.write_bytes(b"old image")
                chrome.write_text(
                    '#!/usr/bin/env bash\n'
                    'for arg; do case "$arg" in --screenshot=*) output=${arg#*=};; esac; done\n'
                    'if [[ "$output" == *first-demo.png ]]; then printf fresh > "$output"; exit 0; fi\n'
                    f'{command}\n',
                    encoding="utf-8",
                )
                chrome.chmod(0o755)

                result = self.shoot(root, snapshots)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("second", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(stale.exists())
                self.assertFalse((snapshots / "first-demo.png").exists())

    def test_shoot_lists_only_images_from_this_run(self) -> None:
        root, snapshots, chrome = self.set_up_screenshots()
        for name in ("first", "second"):
            (snapshots / f"{name}.html").touch()
        (snapshots / "unrelated.png").write_bytes(b"old image")
        chrome.write_text(
            '#!/usr/bin/env bash\n'
            'for arg; do case "$arg" in --screenshot=*) printf fresh > "${arg#*=}";; esac; done\n',
            encoding="utf-8",
        )
        chrome.chmod(0o755)

        result = self.shoot(root, snapshots)

        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [snapshots / f"{name}-demo.png" for name in ("first", "second")]
        self.assertCountEqual(result.stdout.splitlines(), list(map(str, expected)))
        for image in expected:
            self.assertEqual(image.read_bytes(), b"fresh")

    def test_shoot_fails_when_input_is_empty_even_with_old_png(self) -> None:
        root, snapshots, chrome = self.set_up_screenshots()
        (snapshots / "unrelated.png").write_bytes(b"old image")
        chrome.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        chrome.chmod(0o755)

        result = self.shoot(root, snapshots)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HTML", result.stderr)
        self.assertEqual(result.stdout, "")
