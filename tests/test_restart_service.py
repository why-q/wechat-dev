from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "restart-wechat-dev-test.sh"
SYSTEMCTL = r'''case "$1:${3-}" in
    daemon-reload:) ;;
    restart:) : > restarted ;;
    is-active:) printf 'active\n' ;;
    show:--property=NeedDaemonReload) printf 'no\n' ;;
    show:--property=EnvironmentFiles) printf '%s\n' "$PWD/.env $PWD/rag-poc/.env" ;;
    show:--property=MainPID) if [[ -e restarted ]]; then printf '222\n'; else printf '111\n'; fi ;;
    show:--property=InvocationID) if [[ -e restarted ]]; then printf 'new\n'; else printf 'old\n'; fi ;;
    *) exit 2 ;;
esac
'''


def executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)


class RestartServiceTests(unittest.TestCase):
    def run_restart(
        self, startup_log: str, *, root_value: str = "root", rag_value: str = "rag",
    ) -> tuple[subprocess.CompletedProcess[str], bool]:
        with TemporaryDirectory(prefix="restart service ") as tmp:
            root = Path(tmp)
            (root / "wechat-dev-test.service").touch()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            executable(bin_dir / "systemctl", SYSTEMCTL)
            executable(
                bin_dir / "journalctl",
                '[[ $1 == _SYSTEMD_INVOCATION_ID=new ]]\n'
                'printf "%s\n" "$RESTART_TEST_LOG" "Application startup complete."\n',
            )
            executable(bin_dir / "curl", ": > health_checked\nprintf 'ok\\n'\n")

            python = root / "rag-poc/.venv/bin/python"
            python.parent.mkdir(parents=True)
            executable(python, 'exec "$RESTART_TEST_PYTHON" "$@"\n')
            (root / ".env").write_text("TEST_ROOT=root\nTEST_RAG=old\n", encoding="utf-8")
            (root / "rag-poc/.env").write_text("TEST_RAG=rag\n", encoding="utf-8")
            process_env = root / "proc/222/environ"
            process_env.parent.mkdir(parents=True)
            process_env.write_bytes(f"TEST_ROOT={root_value}\0TEST_RAG={rag_value}\0".encode())

            result = subprocess.run(
                ["/bin/bash", "-c", 'source "$1"; restart_service "$PWD" "$PWD/proc"', "bash", str(SCRIPT)],
                cwd=root,
                env={"PATH": str(bin_dir), "RESTART_TEST_PYTHON": sys.executable, "RESTART_TEST_LOG": startup_log},
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result, (root / "health_checked").exists()

    def assert_restart_rejected(self, startup_log: str, diagnostic: str, **environment: str) -> None:
        result, health_checked = self.run_restart(startup_log, **environment)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(diagnostic, result.stderr)
        self.assertNotIn("restart verified:", result.stdout)
        self.assertFalse(health_checked)

    def test_restart_accepts_initialized_and_disabled_rag(self):
        for status in ("initialized", "disabled"):
            with self.subTest(status=status):
                result, health_checked = self.run_restart(f"RAG startup {status}")
                self.assertEqual(result.returncode, 0, result)
                self.assertIn(f"environment=match rag={status} healthz=ok", result.stdout)
                self.assertTrue(health_checked)

    def test_restart_rejects_failed_rag(self):
        self.assert_restart_rejected("RAG startup failed", "RAG responder initialization failed")

    def test_restart_rejects_missing_rag_status(self):
        self.assert_restart_rejected("", "missing RAG startup status for this invocation")

    def test_restart_rejects_mismatched_environment(self):
        for setting in ("root_value", "rag_value"):
            with self.subTest(setting=setting):
                self.assert_restart_rejected(
                    "RAG startup initialized", "loaded service environment does not match both .env files",
                    **{setting: "stale"},
                )
