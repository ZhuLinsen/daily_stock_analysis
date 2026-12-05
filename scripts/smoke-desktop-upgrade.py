"""Native, disposable-runner smoke for SQLite data across desktop installers."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

APP = "Daily Stock Analysis"
BASELINE = "v3.35.0"
BASE_URL = f"https://github.com/ZhuLinsen/daily_stock_analysis/releases/download/{BASELINE}"
BASELINE_SHA = {
    "windows-installer": "b9b46fd7c92fbf3bd4ffdf8802c108ffd7148750e0f406f15c565f29cfd98402",
    "macos-arm64": "f7dc9e869909110a3d02980e771c40b9ab38f348b9ee4484d79f134989387ea5",
    "macos-x64": "a7c13d7d8edff871e77b236bbcdbdfca54cafc39f7d061f1e81e4d64117f072b",
}
DB = Path("data/stock_analysis.db")
REPO = Path(__file__).resolve().parent.parent


def run(*args, timeout=300, **kwargs):
    subprocess.run(args, check=True, timeout=timeout, **kwargs)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def baseline(root, kind, extension):
    path = root / f"daily-stock-analysis-{kind}-{BASELINE}.{extension}"
    curl = "curl.exe" if sys.platform == "win32" else "/usr/bin/curl"
    run(curl, "--fail", "--location", "--retry", "3", "--output", path, f"{BASE_URL}/{path.name}")
    if sha256(path) != BASELINE_SHA[kind]:
        raise AssertionError(f"Unexpected baseline installer digest: {path}")
    return path


def seed_wal(path, label):
    """Commit once into WAL and copy the crash-state family before closing SQLite."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "seed.db"
        cx = sqlite3.connect(source)
        try:
            cx.execute("PRAGMA journal_mode=WAL")
            cx.execute("PRAGMA wal_autocheckpoint=0")
            cx.execute("CREATE TABLE upgrade_probe (value TEXT NOT NULL)")
            cx.execute("INSERT INTO upgrade_probe VALUES ('baseline')")
            cx.commit()
            cx.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            cx.execute("INSERT INTO upgrade_probe VALUES (?)", (label,))
            cx.commit()
            shutil.copyfile(source, path)
            with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as main_only:
                assert main_only.execute("SELECT value FROM upgrade_probe").fetchall() == [("baseline",)]
            wal = Path(str(source) + "-wal")
            assert wal.stat().st_size > 32
            shutil.copyfile(wal, str(path) + "-wal")
        finally:
            cx.close()


def assert_rows(path, *labels, add=None):
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=15)) as cx, cx:
        assert cx.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert cx.execute("SELECT value FROM upgrade_probe ORDER BY rowid").fetchall() == [
            (label,) for label in ("baseline", *labels)
        ]
        if add:
            cx.execute("INSERT INTO upgrade_probe VALUES (?)", (add,))


def mac(root, candidate):
    arch = "arm64" if platform.machine() == "arm64" else "x64"
    old = baseline(root, f"macos-{arch}", "dmg")
    mounted = root / "old-volume"
    mounted.mkdir()
    # This is the only intercepted executable: map the release download URLs to the
    # fresh build and checksum. hdiutil, ditto, sudo and installer logic stay native.
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fixtures = root / "fixtures"
    fixtures.mkdir()
    asset = fixtures / f"daily-stock-analysis-macos-{arch}-v99.0.0.dmg"
    # Hard-link where possible so the large disk image is not duplicated needlessly.
    try:
        os.link(candidate, asset)
    except OSError:
        shutil.copyfile(candidate, asset)
    (fixtures / "SHA256SUMS.txt").write_text(f"{sha256(asset)}  {asset.name}\n", encoding="ascii")
    curl = bin_dir / "curl"
    curl.write_text("""#!/bin/bash
set -euo pipefail
out=""
url=""
while (( $# )); do
  if [[ "$1" == "-o" ]]; then out="$2"; shift 2; else url="$1"; shift; fi
done
case "$url" in
  https://github.com/ZhuLinsen/daily_stock_analysis/releases/download/v99.0.0/*)
    exec /bin/cp "$DSA_SMOKE_RELEASE/${url##*/}" "$out" ;;
  *) echo "Unexpected smoke download URL: $url" >&2; exit 1 ;;
esac
""", encoding="utf-8")
    curl.chmod(0o755)
    run("/usr/bin/hdiutil", "attach", old, "-nobrowse", "-readonly", "-mountpoint", mounted)
    try:
        for scenario in ("import-wal", "keep-existing"):
            case = root / scenario
            case.mkdir()
            applications = case / "Applications"
            applications.mkdir()
            bundle = applications / f"{APP}.app"
            run("/usr/bin/ditto", mounted / bundle.name, bundle)
            runtime = bundle / "Contents/MacOS"
            seed_wal(runtime / DB, "legacy-only")
            target = case / "user-data"
            if scenario == "keep-existing":
                seed_wal(target / DB, "target-only")
            # The root process uses a custom root-owned Applications directory;
            # SQLite must be read and published as the original runner account.
            run("/usr/bin/sudo", "-n", "/usr/sbin/chown", "-R", "root:wheel", applications)
            old_inode = bundle.stat().st_ino
            run(
                "/usr/bin/sudo", "-n", "/usr/bin/env",
                f"PATH={bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
                f"DSA_SMOKE_RELEASE={fixtures}", f"DSA_MACOS_USER_DATA_DIR={target}",
                "/bin/bash", REPO / "scripts/install-macos.sh", "--no-open",
                "--version", "v99.0.0", "--dir", applications,
            )
            assert bundle.stat().st_ino != old_inode, "legacy bundle was not replaced"
            assert not (runtime / DB).exists(), "legacy database copied into candidate bundle"
            assert (target / DB).stat().st_uid == os.getuid(), "SQLite target has wrong owner"
            if scenario == "import-wal":
                assert not Path(str(target / DB) + "-wal").exists(), "unexpected migrated sidecar"
            assert_rows(target / DB, "legacy-only" if scenario == "import-wal" else "target-only")
            run("/usr/bin/sudo", "-n", "/bin/rm", "-rf", applications)
            print(f"Native macOS sudo/DMG check passed: {scenario}", flush=True)
    finally:
        run("/usr/bin/hdiutil", "detach", mounted)


def windows(root, candidate):
    import winreg

    old = baseline(root, "windows-installer", "exe")

    uninstall_key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"

    def registered_packages():
        entries = {}
        for hive, label in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    registry = winreg.OpenKey(hive, uninstall_key, access=winreg.KEY_READ | view)
                except FileNotFoundError:
                    continue
                with registry:
                    for idx in range(winreg.QueryInfoKey(registry)[0]):
                        key = winreg.EnumKey(registry, idx)
                        try:
                            with winreg.OpenKey(registry, key) as entry:
                                name = winreg.QueryValueEx(entry, "DisplayName")[0]
                                # electron-builder's default uninstall display name
                                # includes the version (e.g. Daily Stock Analysis 3.35.0).
                                if name != APP and not name.startswith(f"{APP} "):
                                    continue
                                version = winreg.QueryValueEx(entry, "DisplayVersion")[0]
                                cmd = winreg.QueryValueEx(entry, "UninstallString")[0].strip()
                                binary = cmd.split('"', 2)[1] if cmd.startswith('"') else cmd
                                entries[(label, version, binary)] = Path(binary).parent
                        except FileNotFoundError:
                            continue
        return entries

    def install_package(installer, expected_version):
        # Use the production per-user destination and discover it from the NSIS
        # registration. Silent /D parsing in published assisted installers can
        # fall back to the default folder even with a successful exit code.
        print(f"Running native NSIS installer: {installer.name}", flush=True)
        run(installer, "/S")
        packages = registered_packages()
        matching = {folder for (hive, version, _), folder in packages.items()
                    if hive == "HKCU" and version == expected_version}
        assert len(matching) == 1, f"Expected one per-user NSIS install of {expected_version}; got {packages}"
        folder = matching.pop()
        executable = folder / f"{APP}.exe"
        assert executable.is_file(), f"Installed executable missing: {executable}; contents: {list(folder.glob('*.exe'))}"
        assert (folder / f"Uninstall {APP}.exe").is_file(), f"NSIS uninstaller missing in {folder}"
        return folder, executable

    def read_app_metadata(folder):
        asar_lib = REPO / "apps/dsa-desktop/node_modules/@electron/asar"
        archive = folder / "resources/app.asar"
        output = subprocess.check_output([
            "node", "-e",
            "const [lib, archive] = process.argv.slice(1); "
            "process.stdout.write(require(lib).extractFile(archive, 'package.json'));",
            asar_lib, archive,
        ], timeout=20)
        return json.loads(output)

    def profile(metadata):
        return Path(os.environ["APPDATA"]) / (metadata.get("productName") or metadata["name"]).strip()

    def launch():
        desktop_log = install / "logs/desktop.log"
        previous_size = desktop_log.stat().st_size if desktop_log.exists() else 0
        process = subprocess.Popen([exe])
        try:
            for _ in range(90):
                if process.poll() is not None:
                    raise AssertionError(f"Installed app exited: {process.returncode}")
                if desktop_log.exists():
                    with desktop_log.open("rb") as log:
                        log.seek(previous_size)
                        if b"Backend ready in " in log.read():
                            return
                time.sleep(1)
            raise AssertionError(desktop_log.read_text(errors="replace") if desktop_log.exists() else "No desktop log")
        finally:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False)
            process.wait(timeout=20)

    # Only run on a fresh disposable GitHub-hosted runner, not an actual user's machine.
    assert not registered_packages(), "Refusing to overwrite an existing NSIS installation"
    install, exe = install_package(old, BASELINE.removeprefix("v"))
    old_metadata = read_app_metadata(install)
    assert old_metadata["version"] == BASELINE.removeprefix("v")
    userdata = profile(old_metadata)
    assert not userdata.exists(), f"Refusing to touch an existing desktop profile: {userdata}"
    backup = userdata / ".dsa-desktop-update-backup"
    seed_wal(backup / DB, "legacy-only")
    (backup / "runtime-state.json").write_text(json.dumps({
        "appVersion": BASELINE.removeprefix("v"),
        "files": [DB.as_posix()],  # Simulate legacy manifest omitting a physically present WAL.
    }), encoding="utf-8")
    candidate_dir, candidate_exe = install_package(candidate, "99.0.0")
    assert candidate_dir == install and candidate_exe == exe, "NSIS installed into a different directory"
    candidate_metadata = read_app_metadata(install)
    assert candidate_metadata["version"] == "99.0.0", "NSIS did not replace the old app"
    assert profile(candidate_metadata) == userdata, "NSIS upgrade changed the app profile"
    launch()
    assert not backup.exists(), "completed backup can still replay"
    assert_rows(install / DB, "legacy-only", add="after-upgrade")
    launch()
    assert_rows(install / DB, "legacy-only", "after-upgrade")
    print("Native Windows NSIS upgrade, legacy WAL restoration, and restart passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        parser.error("this check requires a disposable GitHub-hosted runner")
    os_call = {"darwin": mac, "win32": windows}.get(sys.platform)
    if os_call is None:
        parser.error("requires native macOS or Windows")
    with tempfile.TemporaryDirectory(prefix="dsa-upgrade-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve()
        if sys.platform == "darwin":
            # sudo's dropped target user remains able to traverse the fixture root.
            root.chmod(0o755)
        os_call(root, args.candidate.resolve(strict=True))


if __name__ == "__main__":
    main()
