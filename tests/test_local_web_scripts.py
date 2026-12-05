import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "posix", "POSIX quickstart scripts")
class LocalWebScriptsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="dsa quickstart ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "scripts").mkdir()
        for name in ("setup", "start", "check_static_assets.py"):
            path = ROOT / "scripts" / name
            if path.exists():
                shutil.copy2(path, self.root / "scripts" / name)
        (self.root / ".env.example").write_text("STOCK_LIST=600519\n", encoding="utf-8")
        self.log = self.root / "calls"
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "CALLS": str(self.log)}
        self.write_executable(self.bin / "node", "exit 0\n")
        self.write_executable(self.bin / "npm", "printf '11.0.0\\n'\n")
        self.write_executable(
            self.bin / "python3.12",
            'if [ "${1-} ${2-}" = "-m venv" ]; then\n'
            '  printf "venv\\n" >> "$CALLS"\n'
            '  mkdir -p "$3/bin"\n'
            '  cp "$0" "$3/bin/python"\n'
            'elif [ "${1-} ${2-}" = "-m pip" ]; then\n'
            '  printf "pip\\n" >> "$CALLS"\n'
            '  printf "Python dependency detail\\n"\n'
            '  exit "${PIP_STATUS:-0}"\n'
            'elif [ "${1-}" = "-c" ] && [ "${WEBUI_AUTO_BUILD-}" = true ]; then\n'
            '  printf "build auto=%s force=%s\\n" "$WEBUI_AUTO_BUILD" "${WEBUI_FORCE_BUILD-}" >> "$CALLS"\n'
            '  printf "Bundle detail\\n"\n'
            '  printf "npm warning detail\\n" >&2\n'
            '  exit "${BUILD_STATUS:-0}"\n'
            'elif [ "${1-}" = "scripts/check_static_assets.py" ]; then\n'
            '  printf "assets %s\\n" "$*" >> "$CALLS"\n'
            '  exit "${ASSET_STATUS:-0}"\n'
            'elif [ "${1-}" = "main.py" ]; then\n'
            '  printf "start cwd=%s auto=%s %s\\n" "$PWD" "$WEBUI_AUTO_BUILD" "$*" >> "$CALLS"\n'
            '  exit "${START_STATUS:-0}"\n'
            'fi\n',
        )
        shutil.copy2(self.bin / "python3.12", self.bin / "python3.11")

    @staticmethod
    def write_executable(path, body):
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_script(self, name, *args, **env):
        return subprocess.run(
            ["/bin/sh", str(self.root / "scripts" / name), *args],
            cwd=self.bin,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=10,
        )

    def calls(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def test_setup_runs_in_repo_and_preserves_existing_env_on_retry(self):
        res = self.run_script("setup", WEBUI_AUTO_BUILD="false")
        self.assertEqual(res.returncode, 0, res.stderr)
        env_file = self.root / ".env"
        self.assertEqual(env_file.read_text(encoding="utf-8"), "STOCK_LIST=600519\n")
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        env_file.write_text("STOCK_LIST=AAPL\n", encoding="utf-8")
        res = self.run_script("setup")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(env_file.read_text(encoding="utf-8"), "STOCK_LIST=AAPL\n")
        self.assertEqual(self.calls().splitlines().count("venv"), 1)
        self.assertEqual(self.calls().splitlines().count("pip"), 2)
        self.assertEqual(self.calls().count("build auto=true"), 2)

    def test_setup_keeps_progress_and_warnings_without_success_output(self):
        res = self.run_script("setup")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("安装 Python 依赖", res.stdout)
        self.assertIn("安装完成", res.stdout)
        self.assertNotIn("Python dependency detail", res.stdout)
        self.assertNotIn("Bundle detail", res.stdout)
        self.assertIn("npm warning detail", res.stderr)

    def test_setup_respects_explicit_env_file(self):
        res = self.run_script("setup", ENV_FILE="existing.env")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.root / ".env").exists())

    def test_setup_stops_when_pip_fails(self):
        res = self.run_script("setup", PIP_STATUS="17")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Python dependency detail", res.stderr)
        self.assertIn("Python 依赖安装失败", res.stderr)
        self.assertNotIn("build", self.calls())
        self.assertFalse((self.root / ".env").exists())

    def test_setup_shows_original_build_output_on_failure(self):
        res = self.run_script("setup", BUILD_STATUS="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Bundle detail", res.stderr)
        self.assertIn("Web 页面构建失败", res.stderr)
        self.assertFalse((self.root / ".env").exists())

    def test_setup_rebuilds_invalid_existing_assets(self):
        (self.root / "static").mkdir()
        (self.root / "static" / "index.html").touch()
        res = self.run_script("setup", ASSET_STATUS="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("build auto=true force=true", self.calls())
        self.assertFalse((self.root / ".env").exists())

    def test_start_requires_setup_and_valid_assets(self):
        res = self.run_script("start")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("./scripts/setup", res.stderr)
        self.assertEqual(self.run_script("setup").returncode, 0)
        res = self.run_script("start", ASSET_STATUS="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("./scripts/setup", res.stderr)
        self.assertNotIn("start cwd=", self.calls())

    def test_start_uses_localhost_and_propagates_service_exit(self):
        self.assertEqual(self.run_script("setup").returncode, 0)
        res = self.run_script("start", START_STATUS="7")
        self.assertEqual(res.returncode, 7, res.stderr)
        self.assertIn("正在启动", res.stdout)
        self.assertIn("auto=false main.py --serve-only --host 127.0.0.1 --local-web-console --open-browser", self.calls())
        res = self.run_script("start", "--no-open", "--port", "8012")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.calls().splitlines()[-1].endswith(
            "auto=false main.py --serve-only --host 127.0.0.1 --local-web-console --port 8012"
        ))

    def test_start_rejects_invalid_ports_before_bootstrap(self):
        for args in (("--port",), ("--port", "0"), ("--port", "65536"), ("--port", "http")):
            with self.subTest(args=args):
                res = self.run_script("start", *args)
                self.assertEqual(res.returncode, 2)
        self.assertEqual(self.calls(), "")


if __name__ == "__main__":
    unittest.main()
