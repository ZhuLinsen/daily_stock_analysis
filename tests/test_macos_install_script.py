from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-macos.sh"


def _bash_path(path: Path) -> str:
    resolved = path.resolve()
    if os.name != "nt":
        return str(resolved)
    drive = resolved.drive.rstrip(":").lower()
    relative = resolved.relative_to(resolved.anchor).as_posix()
    return f"/mnt/{drive}/{relative}"


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _write_fake_macos_installer_env(
    fake_bin: Path,
    *,
    os_name: str = "Darwin",
    machine: str = "arm64",
    proc_translated: str = "0",
    latest_tag: str = "v3.36.0",
    dmg_payload: bytes = b"fake-dmg-content",
    sha_override: str | None = None,
    has_sha256sums: bool = True,
    include_release_digest: bool = True,
    app_running: bool = False,
    app_starts_after_download: bool = False,
    trace_log: Path,
) -> tuple[str, str]:
    fake_bin.mkdir(parents=True, exist_ok=True)
    actual_sha = hashlib.sha256(dmg_payload).hexdigest()
    manifest_sha = sha_override if sha_override is not None else actual_sha

    _write_exec(
        fake_bin / "uname",
        f"""#!/usr/bin/env bash
case "${{1:-}}" in
  -s) printf '%s\\n' {shlex.quote(os_name)} ;;
  -m) printf '%s\\n' {shlex.quote(machine)} ;;
  *) printf '%s\\n' {shlex.quote(os_name)} ;;
esac
""",
    )

    _write_exec(
        fake_bin / "sysctl",
        f"""#!/usr/bin/env bash
if [[ "$*" == *"sysctl.proc_translated"* ]]; then
  printf '%s\\n' {shlex.quote(proc_translated)}
  exit 0
fi
exit 1
""",
    )

    payload_file = fake_bin / "_dmg_payload.bin"
    payload_file.write_bytes(dmg_payload)
    payload_arg = _bash_path(payload_file)
    trace_arg = _bash_path(trace_log)
    digest_field = f'"digest": "sha256:{manifest_sha}",' if include_release_digest else ""
    sums_branch = (
        f"""  cat <<EOF > "${{out}}"
{manifest_sha}  daily-stock-analysis-macos-arm64-${{tag}}.dmg
{manifest_sha}  daily-stock-analysis-macos-x64-${{tag}}.dmg
EOF
  exit 0"""
        if has_sha256sums
        else "  exit 22"
    )

    _write_exec(
        fake_bin / "curl",
        f"""#!/usr/bin/env bash
out=""
url=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o)
      out="$2"
      shift 2
      ;;
    -H|--retry|--connect-timeout)
      shift 2
      ;;
    -*)
      shift
      ;;
    *)
      url="$1"
      shift
      ;;
  esac
done
printf 'curl %s\\n' "${{url}}" >> {shlex.quote(trace_arg)}
if [[ "${{url}}" == */releases/latest ]] || [[ "${{url}}" == */releases/tags/* ]]; then
  tag={shlex.quote(latest_tag)}
  if [[ "${{url}}" == */releases/tags/* ]]; then
    tag="${{url##*/}}"
  fi
  cat <<EOF
{{
  "tag_name": "${{tag}}",
  "assets": [
    {{
      "name": "daily-stock-analysis-macos-arm64-${{tag}}.dmg",
      "uploader": {{"login": "github-actions[bot]", "name": "ignored-nested-name"}},
      {digest_field}
      "size": 12345
    }},
    {{
      "name": "daily-stock-analysis-macos-x64-${{tag}}.dmg",
      "uploader": {{"login": "github-actions[bot]"}},
      {digest_field}
      "size": 12345
    }}
  ]
}}
EOF
  exit 0
fi
if [[ "${{url}}" == */SHA256SUMS.txt ]]; then
  tag="$(printf '%s' "${{url}}" | sed -E 's|.*/download/([^/]+)/SHA256SUMS\\.txt|\\1|')"
{sums_branch}
fi
if [[ "${{url}}" == *.dmg ]]; then
  cp {shlex.quote(payload_arg)} "${{out}}"
  exit 0
fi
exit 22
""",
    )

    _write_exec(
        fake_bin / "shasum",
        f"""#!/usr/bin/env bash
target="${{@: -1}}"
printf '%s  %s\\n' {shlex.quote(actual_sha)} "${{target}}"
""",
    )

    _write_exec(
        fake_bin / "hdiutil",
        f"""#!/usr/bin/env bash
printf 'hdiutil %s\\n' "$*" >> {shlex.quote(trace_arg)}
if [[ "$1" == "attach" ]]; then
  mountpoint=""
  while [[ $# -gt 0 ]]; do
    if [[ "$1" == "-mountpoint" ]]; then
      mountpoint="$2"
      shift 2
    else
      shift
    fi
  done
  mkdir -p "${{mountpoint}}/Daily Stock Analysis.app/Contents/MacOS"
  printf '#!/usr/bin/env bash\\necho ok\\n' > "${{mountpoint}}/Daily Stock Analysis.app/Contents/MacOS/Daily Stock Analysis"
  chmod +x "${{mountpoint}}/Daily Stock Analysis.app/Contents/MacOS/Daily Stock Analysis"
  exit 0
fi
if [[ "$1" == "detach" ]]; then
  exit 0
fi
exit 1
""",
    )

    _write_exec(
        fake_bin / "ditto",
        f"""#!/usr/bin/env bash
printf 'ditto %s -> %s\\n' "$1" "$2" >> {shlex.quote(trace_arg)}
cp -R "$1" "$2"
""",
    )

    pgrep_counter = fake_bin / "_pgrep_count"
    pgrep_counter_arg = _bash_path(pgrep_counter)
    if app_starts_after_download:
        pgrep_body = f"""#!/usr/bin/env bash
count=0
if [[ -f {shlex.quote(pgrep_counter_arg)} ]]; then
  count="$(cat {shlex.quote(pgrep_counter_arg)})"
fi
count=$((count + 1))
printf '%s' "${{count}}" > {shlex.quote(pgrep_counter_arg)}
if [[ "${{count}}" -ge 2 ]]; then
  exit 0
fi
exit 1
"""
    else:
        pgrep_body = f"""#!/usr/bin/env bash
exit {0 if app_running else 1}
"""
    _write_exec(fake_bin / "pgrep", pgrep_body)

    _write_exec(
        fake_bin / "xattr",
        f"""#!/usr/bin/env bash
printf 'xattr %s\\n' "$*" >> {shlex.quote(trace_arg)}
exit 0
""",
    )

    _write_exec(
        fake_bin / "open",
        f"""#!/usr/bin/env bash
printf 'open %s\\n' "$*" >> {shlex.quote(trace_arg)}
exit 0
""",
    )

    return actual_sha, manifest_sha


def _run_installer(
    fake_bin: Path,
    args: list[str],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    quoted_args = " ".join(shlex.quote(arg) for arg in args)
    env_exports = ""
    if extra_env:
        env_exports = "".join(
            f"export {k}={shlex.quote(v)}; " for k, v in extra_env.items()
        )
    return subprocess.run(
        [
            "bash",
            "-c",
            f'PATH={shlex.quote(_bash_path(fake_bin))}:"$PATH"; export PATH; '
            f"{env_exports}"
            f"bash {shlex.quote(_bash_path(INSTALL_SCRIPT))} {quoted_args}",
        ],
        cwd=REPO_ROOT,
        env=os.environ.copy(),
        check=False,
        capture_output=True,
        text=True,
    )


def test_macos_install_script_syntax_and_lf_line_endings() -> None:
    raw = INSTALL_SCRIPT.read_bytes()
    assert b"\r\n" not in raw, "scripts/install-macos.sh must use LF line endings"

    res = subprocess.run(
        ["bash", "-n", _bash_path(INSTALL_SCRIPT)],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr


def test_macos_install_script_detects_rosetta_and_intel_arch_in_dry_run(tmp_path: Path) -> None:
    rosetta_bin = tmp_path / "rosetta_bin"
    rosetta_trace = tmp_path / "rosetta.log"
    _write_fake_macos_installer_env(
        rosetta_bin,
        machine="x86_64",
        proc_translated="1",
        latest_tag="v3.36.1",
        trace_log=rosetta_trace,
    )
    res_rosetta = _run_installer(rosetta_bin, ["--dry-run"])
    assert res_rosetta.returncode == 0, res_rosetta.stderr
    assert "Architecture: arm64" in res_rosetta.stdout
    assert "daily-stock-analysis-macos-arm64-v3.36.1.dmg" in res_rosetta.stdout
    assert "Rosetta 2" in res_rosetta.stderr

    intel_bin = tmp_path / "intel_bin"
    intel_trace = tmp_path / "intel.log"
    _write_fake_macos_installer_env(
        intel_bin,
        machine="x86_64",
        proc_translated="0",
        latest_tag="v3.36.1",
        trace_log=intel_trace,
    )
    res_intel = _run_installer(intel_bin, ["--dry-run"])
    assert res_intel.returncode == 0, res_intel.stderr
    assert "Architecture: x64" in res_intel.stdout
    assert "daily-stock-analysis-macos-x64-v3.36.1.dmg" in res_intel.stdout


def test_macos_install_script_verifies_sha256_and_installs_atomically(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    install_dir.mkdir()
    existing_app = install_dir / "Daily Stock Analysis.app"
    existing_app.mkdir()
    (existing_app / "OLD_MARKER").write_text("old", encoding="utf-8")

    actual_sha, _ = _write_fake_macos_installer_env(
        fake_bin,
        machine="arm64",
        latest_tag="v3.36.2",
        trace_log=trace_log,
    )

    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--version", "3.36.2"],
    )
    assert res.returncode == 0, res.stderr
    assert f"SHA-256 verified: {actual_sha}" in res.stdout
    installed_exec = install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS" / "Daily Stock Analysis"
    assert installed_exec.is_file()
    assert not (existing_app / "OLD_MARKER").exists()

    trace = trace_log.read_text(encoding="utf-8")
    assert "hdiutil attach" in trace
    assert "hdiutil detach" in trace
    assert "xattr -dr com.apple.quarantine" in trace
    assert "open " in trace


def test_macos_install_script_respects_no_open_flag(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    install_dir.mkdir()

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
    )
    assert res.returncode == 0, res.stderr
    trace = trace_log.read_text(encoding="utf-8")
    assert "open " not in trace


def test_macos_install_script_rejects_sha256_mismatch_without_touching_existing_app(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    install_dir.mkdir()
    existing_app = install_dir / "Daily Stock Analysis.app"
    existing_app.mkdir()
    marker = existing_app / "KEEP_ME"
    marker.write_text("intact", encoding="utf-8")

    _write_fake_macos_installer_env(
        fake_bin,
        sha_override="0" * 64,
        trace_log=trace_log,
    )

    res = _run_installer(fake_bin, ["--dir", _bash_path(install_dir)])
    assert res.returncode != 0
    assert "SHA-256 mismatch" in res.stderr
    assert marker.read_text(encoding="utf-8") == "intact"
    trace = trace_log.read_text(encoding="utf-8")
    assert "hdiutil attach" not in trace


def test_macos_install_script_refuses_when_app_running_or_invalid_args(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    install_dir.mkdir()

    _write_fake_macos_installer_env(
        fake_bin,
        app_running=True,
        trace_log=trace_log,
    )

    res_running = _run_installer(fake_bin, ["--dir", _bash_path(install_dir)])
    assert res_running.returncode != 0
    assert "currently running" in res_running.stderr

    res_bad_ver = _run_installer(fake_bin, ["--version", "../evil", "--dry-run"])
    assert res_bad_ver.returncode != 0
    assert "Invalid release tag format" in res_bad_ver.stderr

    res_bad_arch = _run_installer(fake_bin, ["--arch", "ppc", "--dry-run"])
    assert res_bad_arch.returncode != 0
    assert "Unsupported --arch" in res_bad_arch.stderr


def test_macos_install_script_falls_back_to_release_api_digest_when_sha256sums_missing(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    install_dir.mkdir()

    actual_sha, _ = _write_fake_macos_installer_env(
        fake_bin,
        latest_tag="v3.35.0",
        has_sha256sums=False,
        include_release_digest=True,
        trace_log=trace_log,
    )

    res = _run_installer(fake_bin, ["--dir", _bash_path(install_dir), "--no-open"])
    assert res.returncode == 0, res.stderr
    assert "GitHub Release API digest" in res.stdout
    assert f"SHA-256 verified: {actual_sha}" in res.stdout
    assert (install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS" / "Daily Stock Analysis").is_file()

    # Fail closed if neither SHA256SUMS.txt nor Release API digest is available.
    fake_bin_no_sha = tmp_path / "bin_no_sha"
    trace_no_sha = tmp_path / "trace_no_sha.log"
    _write_fake_macos_installer_env(
        fake_bin_no_sha,
        latest_tag="v3.35.0",
        has_sha256sums=False,
        include_release_digest=False,
        trace_log=trace_no_sha,
    )
    res_fail = _run_installer(fake_bin_no_sha, ["--dir", _bash_path(install_dir), "--version", "v3.35.0", "--no-open"])
    assert res_fail.returncode != 0
    assert "No valid SHA-256 checksum" in res_fail.stderr


def _create_uncheckpointed_wal_pair(
    scratch_root: Path,
    legacy_db_path: Path,
    *,
    baseline_row: tuple[str, str] = ("600519", "baseline"),
    wal_only_row: tuple[str, str] = ("000001", "legacy-wal-committed"),
    target_db_path: Path | None = None,
    target_update_row: tuple[str, str] | None = None,
) -> None:
    """Create a real SQLite WAL database whose latest committed row exists ONLY in -wal.

    Optionally also clone the baseline DB to ``target_db_path`` and write a newer
    committed row cleanly (no target -wal/-shm) so any stale WAL replay overwrites it.
    """
    work = scratch_root / "_sqlite_seed"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    seed_db = work / "seed.db"

    conn = sqlite3.connect(str(seed_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
        conn.execute("INSERT INTO analysis_history(code, summary) VALUES (?, ?)", baseline_row)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    if target_db_path is not None:
        target_db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_db, target_db_path)
        tconn = sqlite3.connect(str(target_db_path))
        try:
            tconn.execute("PRAGMA journal_mode=DELETE")
            if target_update_row is not None:
                tconn.execute(
                    "INSERT OR REPLACE INTO analysis_history(code, summary) VALUES (?, ?)",
                    target_update_row,
                )
            tconn.commit()
        finally:
            tconn.close()
        assert not Path(f"{target_db_path}-wal").exists()
        assert not Path(f"{target_db_path}-shm").exists()

    # Keep a connection open while snapshotting .db + -wal + -shm so the new committed
    # row remains uncheckpointed in -wal on disk (exact crash/unclean-exit state).
    conn_wal = sqlite3.connect(str(seed_db))
    try:
        conn_wal.execute("PRAGMA journal_mode=WAL")
        conn_wal.execute("PRAGMA wal_autocheckpoint=0")
        conn_wal.execute(
            "INSERT OR REPLACE INTO analysis_history(code, summary) VALUES (?, ?)",
            wal_only_row,
        )
        conn_wal.commit()

        wal_file = Path(f"{seed_db}-wal")
        assert wal_file.is_file() and wal_file.stat().st_size > 0
        legacy_db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_db, legacy_db_path)
        shutil.copy2(wal_file, Path(f"{legacy_db_path}-wal"))
        shm_file = Path(f"{seed_db}-shm")
        if shm_file.is_file():
            shutil.copy2(shm_file, Path(f"{legacy_db_path}-shm"))
    finally:
        conn_wal.close()
    shutil.rmtree(work, ignore_errors=True)


def _read_sqlite_rows_and_integrity(db_path: Path) -> tuple[list[tuple[str, str]], str]:
    conn = sqlite3.connect(str(db_path))
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        rows = conn.execute(
            "SELECT code, summary FROM analysis_history ORDER BY code"
        ).fetchall()
        return rows, str(integrity)
    finally:
        conn.close()


def test_macos_install_script_preserves_legacy_in_bundle_data_without_overwriting_userdata(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    user_data_dir = tmp_path / "UserData"
    install_dir.mkdir()
    user_data_dir.mkdir()

    legacy_macos = install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS"
    (legacy_macos / "data").mkdir(parents=True)
    (legacy_macos / ".env").write_text("GEMINI_API_KEY=legacy-key\n", encoding="utf-8")
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_macos / "data" / "stock_analysis.db",
        baseline_row=("600519", "baseline-record"),
        wal_only_row=("000001", "committed-in-wal-only"),
    )
    # Pre-existing .env in userData must not be overwritten, while missing DB must be preserved via SQLite Backup API.
    (user_data_dir / ".env").write_text("GEMINI_API_KEY=newer-userdata-key\n", encoding="utf-8")

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res.returncode == 0, res.stderr
    assert (user_data_dir / ".env").read_text(encoding="utf-8") == "GEMINI_API_KEY=newer-userdata-key\n"

    migrated_db = user_data_dir / "data" / "stock_analysis.db"
    assert migrated_db.is_file()
    assert not Path(f"{migrated_db}-wal").exists()
    assert not Path(f"{migrated_db}-shm").exists()
    assert not Path(f"{migrated_db}-journal").exists()
    rows, integrity = _read_sqlite_rows_and_integrity(migrated_db)
    assert integrity == "ok"
    assert rows == [
        ("000001", "committed-in-wal-only"),
        ("600519", "baseline-record"),
    ]


def test_macos_install_script_skips_entire_legacy_sqlite_family_when_target_db_exists(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    user_data_dir = tmp_path / "UserData"
    install_dir.mkdir()
    user_data_dir.mkdir()

    legacy_macos = install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS"
    legacy_db = legacy_macos / "data" / "stock_analysis.db"
    target_db = user_data_dir / "data" / "stock_analysis.db"
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_db,
        baseline_row=("600519", "baseline-record"),
        wal_only_row=("600519", "stale-legacy-wal-overwrite"),
        target_db_path=target_db,
        target_update_row=("600519", "newer-target-analysis"),
    )

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res.returncode == 0, res.stderr
    # Stale legacy -wal / -shm MUST NOT be copied next to the existing target DB.
    assert not Path(f"{target_db}-wal").exists()
    assert not Path(f"{target_db}-shm").exists()
    assert not Path(f"{target_db}-journal").exists()
    rows, integrity = _read_sqlite_rows_and_integrity(target_db)
    assert integrity == "ok"
    assert rows == [("600519", "newer-target-analysis")]


def test_macos_install_script_aborts_upgrade_when_legacy_sqlite_db_is_corrupt(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    user_data_dir = tmp_path / "UserData"
    install_dir.mkdir()
    user_data_dir.mkdir()

    existing_app = install_dir / "Daily Stock Analysis.app"
    legacy_macos = existing_app / "Contents" / "MacOS"
    (legacy_macos / "data").mkdir(parents=True)
    (existing_app / "KEEP_OLD").write_text("intact", encoding="utf-8")
    (legacy_macos / "data" / "stock_analysis.db").write_text("not-a-valid-sqlite-db", encoding="utf-8")

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res.returncode != 0
    assert "Failed to preserve legacy SQLite database" in res.stderr
    assert (existing_app / "KEEP_OLD").read_text(encoding="utf-8") == "intact"
    assert not (user_data_dir / "data" / "stock_analysis.db").exists()
    if (user_data_dir / "data").exists():
        assert list((user_data_dir / "data").iterdir()) == []


def _create_readonly_hot_rollback_journal_fixture(
    scratch_root: Path,
    legacy_db_path: Path,
) -> None:
    """Create a real read-only SQLite DB + hot rollback journal (-journal) with spilled dirty pages."""
    work = scratch_root / "_sqlite_hot_journal_seed"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    seed_db = work / "seed.db"

    conn = sqlite3.connect(str(seed_db), isolation_level=None)
    try:
        conn.execute("PRAGMA page_size=4096")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
        conn.execute("CREATE TABLE padding_blob (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO analysis_history(code, summary) VALUES (?, ?)",
            ("600519", "committed-before-crash"),
        )
        # Keep page cache tiny so uncommitted writes spill directly into seed.db
        # while the pre-transaction pages remain in seed.db-journal.
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE analysis_history SET summary = ? WHERE code = ?",
            ("uncommitted-dirty-write", "600519"),
        )
        conn.execute(
            "INSERT INTO analysis_history(code, summary) VALUES (?, ?)",
            ("999999", "uncommitted-ghost-row"),
        )
        big_payload = "X" * 3500
        for idx in range(40):
            conn.execute("INSERT INTO padding_blob(id, payload) VALUES (?, ?)", (idx, big_payload))

        journal_file = Path(f"{seed_db}-journal")
        assert journal_file.is_file() and journal_file.stat().st_size > 0
        legacy_db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_db, legacy_db_path)
        shutil.copy2(journal_file, Path(f"{legacy_db_path}-journal"))
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    shutil.rmtree(work, ignore_errors=True)
    os.chmod(legacy_db_path, 0o444)
    os.chmod(Path(f"{legacy_db_path}-journal"), 0o444)


def test_macos_install_script_fails_closed_on_orphaned_target_sqlite_sidecar(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    user_data_dir = tmp_path / "UserData"
    install_dir.mkdir()
    user_data_dir.mkdir()

    existing_app = install_dir / "Daily Stock Analysis.app"
    legacy_macos = existing_app / "Contents" / "MacOS"
    legacy_macos.mkdir(parents=True)
    (existing_app / "KEEP_OLD").write_text("intact", encoding="utf-8")
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_macos / "data" / "stock_analysis.db",
        baseline_row=("600519", "baseline-record"),
        wal_only_row=("000001", "committed-in-wal-only"),
    )
    # Orphaned target sidecar without target stock_analysis.db must fail closed.
    target_data = user_data_dir / "data"
    target_data.mkdir(parents=True)
    orphan_wal = target_data / "stock_analysis.db-wal"
    orphan_wal.write_bytes(b"orphaned-wal-bytes")

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res.returncode != 0
    assert "orphaned SQLite sidecar" in res.stderr
    assert (existing_app / "KEEP_OLD").read_text(encoding="utf-8") == "intact"
    assert not (target_data / "stock_analysis.db").exists()
    assert orphan_wal.read_bytes() == b"orphaned-wal-bytes"


def test_macos_install_script_recovers_readonly_hot_rollback_journal_via_staging(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    trace_log = tmp_path / "trace.log"
    install_dir = tmp_path / "Applications"
    user_data_dir = tmp_path / "UserData"
    install_dir.mkdir()
    user_data_dir.mkdir()

    legacy_macos = install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS"
    legacy_db = legacy_macos / "data" / "stock_analysis.db"
    _create_readonly_hot_rollback_journal_fixture(tmp_path, legacy_db)

    try:
        _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
        res = _run_installer(
            fake_bin,
            ["--dir", _bash_path(install_dir), "--no-open"],
            extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
        )
        assert res.returncode == 0, res.stderr
        migrated_db = user_data_dir / "data" / "stock_analysis.db"
        assert migrated_db.is_file()
        assert not Path(f"{migrated_db}-journal").exists()
        assert not Path(f"{migrated_db}-wal").exists()
        assert not Path(f"{migrated_db}-shm").exists()
        rows, integrity = _read_sqlite_rows_and_integrity(migrated_db)
        assert integrity == "ok"
        assert rows == [("600519", "committed-before-crash")]
    finally:
        for p in (legacy_db, Path(f"{legacy_db}-journal")):
            if p.exists():
                os.chmod(p, 0o666)


def test_macos_install_script_sqlite3_cli_handles_quotes_relative_dir_and_contested_ln(
    tmp_path: Path,
) -> None:
    # 1) Verify sqlite3 CLI path with space + apostrophe in userData dir name AND relative --dir.
    fake_bin = tmp_path / "bin_cli"
    trace_log = tmp_path / "trace_cli.log"
    sqlite3_log = tmp_path / "sqlite3_calls.log"
    install_dir = tmp_path / "Applications_cli"
    user_data_dir = tmp_path / "User's Data"
    install_dir.mkdir()
    user_data_dir.mkdir()

    legacy_macos = install_dir / "Daily Stock Analysis.app" / "Contents" / "MacOS"
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_macos / "data" / "stock_analysis.db",
        baseline_row=("600519", "baseline-record"),
        wal_only_row=("000001", "committed-in-wal-only"),
    )

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)
    _write_exec(
        fake_bin / "sqlite3",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf 'sqlite3 %s\\n' "$*" >> "{_bash_path(sqlite3_log)}"
exec python3 - "$@" <<'PY'
import os, sqlite3, sys
from pathlib import Path
args = sys.argv[1:]
read_only = False
if args and args[0] == "-readonly":
    read_only = True
    args = args[1:]
db_path = args[0]
cmds = args[1:]
if len(cmds) == 1 and cmds[0].strip().lower() == "pragma integrity_check;":
    conn = sqlite3.connect(db_path)
    try:
        print(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()
    sys.exit(0)
backup_target = None
for c in cmds:
    if c.startswith(".backup "):
        backup_target = c.split(" ", 1)[1].strip()
if not backup_target:
    sys.exit(2)
if read_only:
    src = sqlite3.connect(f"{{Path(os.path.abspath(db_path)).as_uri()}}?mode=ro", uri=True, timeout=5.0)
else:
    src = sqlite3.connect(db_path, timeout=5.0)
dst = sqlite3.connect(backup_target, timeout=5.0)
try:
    src.backup(dst)
    dst.commit()
finally:
    dst.close()
    src.close()
PY
""",
    )

    # Pass a RELATIVE --dir from tmp_path so relative source paths + cd into tmp_dir are verified.
    cmd = (
        f'PATH={shlex.quote(_bash_path(fake_bin))}:"$PATH"; export PATH; '
        f"export DSA_MACOS_USER_DATA_DIR={shlex.quote(_bash_path(user_data_dir))}; "
        f"cd {shlex.quote(_bash_path(tmp_path))} && "
        f"bash {shlex.quote(_bash_path(INSTALL_SCRIPT))} --dir ./Applications_cli --no-open"
    )
    res_ok = subprocess.run(
        ["bash", "-c", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    assert ".backup ./stock_analysis.db" in sqlite3_log.read_text(encoding="utf-8")
    rows, integrity = _read_sqlite_rows_and_integrity(user_data_dir / "data" / "stock_analysis.db")
    assert integrity == "ok"
    assert rows == [("000001", "committed-in-wal-only"), ("600519", "baseline-record")]

    # 2) Verify genuine contested ln(1): inject the concurrent winner INSIDE a ln wrapper
    # right before delegating to the real ln binary so real EEXIST fires during publish,
    # rolling back TARGET_APP cleanly while preserving the concurrent winner's rows.
    fake_bin_race = tmp_path / "bin_race"
    ln_calls_log = tmp_path / "ln_calls.log"
    install_dir_race = tmp_path / "Applications_race"
    user_data_race = tmp_path / "UserData_race"
    install_dir_race.mkdir()
    user_data_race.mkdir()
    existing_race_app = install_dir_race / "Daily Stock Analysis.app"
    legacy_race_macos = existing_race_app / "Contents" / "MacOS"
    legacy_race_macos.mkdir(parents=True)
    (existing_race_app / "KEEP_OLD").write_text("intact", encoding="utf-8")
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_race_macos / "data" / "stock_analysis.db",
        baseline_row=("600519", "legacy-loser"),
        wal_only_row=("000001", "legacy-wal-loser"),
    )
    _write_fake_macos_installer_env(fake_bin_race, trace_log=tmp_path / "trace_race.log")
    _write_exec(
        fake_bin_race / "ln",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf 'ln %s\\n' "$*" >> "{_bash_path(ln_calls_log)}"
dest="${{@: -1}}"
if [[ "${{dest}}" == *"/data/stock_analysis.db" ]] && [[ ! -e "${{dest}}" ]]; then
  python3 - "${{dest}}" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
    conn.execute("INSERT INTO analysis_history(code, summary) VALUES ('600519', 'concurrent-winner')")
    conn.commit()
finally:
    conn.close()
PY
fi
PATH="${{PATH#*:}}" exec ln "$@"
""",
    )

    race_target_db = user_data_race / "data" / "stock_analysis.db"
    res_race = _run_installer(
        fake_bin_race,
        ["--dir", _bash_path(install_dir_race), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_race)},
    )
    assert res_race.returncode != 0
    assert ln_calls_log.exists() and "stock_analysis.db" in ln_calls_log.read_text(encoding="utf-8")
    assert (existing_race_app / "KEEP_OLD").read_text(encoding="utf-8") == "intact"
    race_rows, race_integrity = _read_sqlite_rows_and_integrity(race_target_db)
    assert race_integrity == "ok"
    assert race_rows == [("600519", "concurrent-winner")]


def test_macos_install_script_failed_swap_does_not_publish_stale_db_before_retry(
    tmp_path: Path,
) -> None:
    fake_bin_fail = tmp_path / "bin_swap_fail"
    install_dir = tmp_path / "Applications_swap"
    user_data_dir = tmp_path / "UserData_swap"
    install_dir.mkdir()
    user_data_dir.mkdir()

    existing_app = install_dir / "Daily Stock Analysis.app"
    legacy_macos = existing_app / "Contents" / "MacOS"
    legacy_macos.mkdir(parents=True)
    (existing_app / "KEEP_OLD").write_text("v1", encoding="utf-8")
    legacy_db = legacy_macos / "data" / "stock_analysis.db"
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_db,
        baseline_row=("600519", "v1-before-failed-swap"),
        wal_only_row=("000001", "v1-wal"),
    )

    _write_fake_macos_installer_env(fake_bin_fail, trace_log=tmp_path / "trace_fail.log")
    _write_exec(
        fake_bin_fail / "mv",
        """#!/usr/bin/env bash
if [[ "$1" == *".installing."* ]]; then
  exit 1
fi
PATH="${PATH#*:}" exec mv "$@"
""",
    )
    res_fail = _run_installer(
        fake_bin_fail,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res_fail.returncode != 0
    # Failed swap must restore legacy TARGET_APP AND must NOT publish userData/data/stock_analysis.db.
    assert (existing_app / "KEEP_OLD").read_text(encoding="utf-8") == "v1"
    assert not (user_data_dir / "data" / "stock_analysis.db").exists()

    # Legacy app resumes and writes a newer committed row before the next install attempt.
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO analysis_history(code, summary) VALUES (?, ?)",
            ("600519", "v2-written-after-failed-swap"),
        )
        conn.commit()
    finally:
        conn.close()

    fake_bin_ok = tmp_path / "bin_swap_ok"
    _write_fake_macos_installer_env(fake_bin_ok, trace_log=tmp_path / "trace_ok.log")
    res_ok = _run_installer(
        fake_bin_ok,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res_ok.returncode == 0, res_ok.stderr
    rows, integrity = _read_sqlite_rows_and_integrity(user_data_dir / "data" / "stock_analysis.db")
    assert integrity == "ok"
    assert rows == [
        ("000001", "v1-wal"),
        ("600519", "v2-written-after-failed-swap"),
    ]


def test_macos_install_script_rejects_invalid_target_db_and_incomplete_legacy_family(
    tmp_path: Path,
) -> None:
    # A) Target stock_analysis.db is a directory (not a regular file) -> must fail closed.
    fake_bin = tmp_path / "bin_invalid"
    _write_fake_macos_installer_env(fake_bin, trace_log=tmp_path / "trace_invalid.log")

    install_dir_a = tmp_path / "AppA"
    user_data_a = tmp_path / "UserDataA"
    install_dir_a.mkdir()
    (user_data_a / "data" / "stock_analysis.db").mkdir(parents=True)
    app_a = install_dir_a / "Daily Stock Analysis.app"
    (app_a / "Contents" / "MacOS").mkdir(parents=True)
    (app_a / "KEEP_OLD").write_text("intact-a", encoding="utf-8")
    _create_uncheckpointed_wal_pair(
        tmp_path,
        app_a / "Contents" / "MacOS" / "data" / "stock_analysis.db",
    )
    res_a = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir_a), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_a)},
    )
    assert res_a.returncode != 0
    assert "not a regular file" in res_a.stderr
    assert (app_a / "KEEP_OLD").read_text(encoding="utf-8") == "intact-a"

    # B) Orphaned target -wal even when legacy bundle has NO DB files -> must fail closed.
    install_dir_b = tmp_path / "AppB"
    user_data_b = tmp_path / "UserDataB"
    install_dir_b.mkdir()
    (user_data_b / "data").mkdir(parents=True)
    (user_data_b / "data" / "stock_analysis.db-wal").write_bytes(b"orphan-wal")
    app_b = install_dir_b / "Daily Stock Analysis.app"
    (app_b / "Contents" / "MacOS").mkdir(parents=True)
    (app_b / "KEEP_OLD").write_text("intact-b", encoding="utf-8")
    res_b = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir_b), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_b)},
    )
    assert res_b.returncode != 0
    assert "orphaned SQLite sidecar" in res_b.stderr
    assert (app_b / "KEEP_OLD").read_text(encoding="utf-8") == "intact-b"

    # C) Legacy bundle has ONLY sidecar (-wal without main DB) -> must fail closed.
    install_dir_c = tmp_path / "AppC"
    user_data_c = tmp_path / "UserDataC"
    install_dir_c.mkdir()
    user_data_c.mkdir()
    app_c = install_dir_c / "Daily Stock Analysis.app"
    (app_c / "Contents" / "MacOS" / "data").mkdir(parents=True)
    (app_c / "KEEP_OLD").write_text("intact-c", encoding="utf-8")
    (app_c / "Contents" / "MacOS" / "data" / "stock_analysis.db-wal").write_bytes(b"legacy-orphan-wal")
    res_c = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir_c), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_c)},
    )
    assert res_c.returncode != 0
    assert "incomplete legacy SQLite" in res_c.stderr
    assert (app_c / "KEEP_OLD").read_text(encoding="utf-8") == "intact-c"


def test_macos_install_script_recovers_interrupted_previous_bundle_and_pending_marker(
    tmp_path: Path,
) -> None:
    # Simulate a previous installer process killed right after moving TARGET_APP to
    # .Daily Stock Analysis.app.previous.99999 and persisting .dsa-sqlite-pending-migration.
    fake_bin = tmp_path / "bin_recover"
    install_dir = tmp_path / "Applications_recover"
    user_data_dir = tmp_path / "UserData_recover"
    install_dir.mkdir()
    staged_dir = user_data_dir / "data" / ".dsa-sqlite-migrate.killed1"
    staged_dir.mkdir(parents=True)
    staged_db = staged_dir / "stock_analysis.db"
    _create_uncheckpointed_wal_pair(
        tmp_path,
        staged_db,
        baseline_row=("600519", "recovered-after-sigkill"),
        wal_only_row=("000001", "recovered-wal"),
    )
    # Collapse staged DB to single verified snapshot (matching what stage_sqlite_database_backup writes).
    conn = sqlite3.connect(str(staged_db))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    (user_data_dir / "data" / ".dsa-sqlite-pending-migration").write_text(
        ".dsa-sqlite-migrate.killed1/stock_analysis.db\n",
        encoding="utf-8",
    )
    prev_bundle = install_dir / ".Daily Stock Analysis.app.previous.99999"
    (prev_bundle / "Contents" / "MacOS").mkdir(parents=True)
    (prev_bundle / "Contents" / "MacOS" / ".env").write_text("GEMINI_API_KEY=from-interrupted-prev\n", encoding="utf-8")

    _write_fake_macos_installer_env(fake_bin, trace_log=tmp_path / "trace_recover.log")
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data_dir)},
    )
    assert res.returncode == 0, res.stderr
    assert not prev_bundle.exists()
    assert not (user_data_dir / "data" / ".dsa-sqlite-pending-migration").exists()
    assert not staged_dir.exists()
    assert (user_data_dir / ".env").read_text(encoding="utf-8") == "GEMINI_API_KEY=from-interrupted-prev\n"
    rows, integrity = _read_sqlite_rows_and_integrity(user_data_dir / "data" / "stock_analysis.db")
    assert integrity == "ok"
    assert rows == [("000001", "recovered-wal"), ("600519", "recovered-after-sigkill")]


@pytest.mark.parametrize(
    "target_state",
    ["empty", "populated", "orphaned_journal", "already_published", "desktop_published", "empty_already_set_aside"],
)
def test_macos_install_script_retries_pending_migration_after_bundle_swap(
    tmp_path: Path, target_state: str,
) -> None:
    install_dir = tmp_path / "Applications"
    current_app = install_dir / "Daily Stock Analysis.app"
    current_app.mkdir(parents=True)
    (current_app / "KEEP_CURRENT").write_text("new bundle", encoding="utf-8")
    user_data = tmp_path / "UserData"
    data_dir = user_data / "data"
    stage_dir = data_dir / ".dsa-sqlite-migrate.interrupted"
    stage_dir.mkdir(parents=True)
    snapshot = stage_dir / "stock_analysis.db"
    legacy_db = (
        install_dir / ".Daily Stock Analysis.app.previous.99999" / "Contents" / "MacOS"
        / "data" / "stock_analysis.db"
    )
    _create_uncheckpointed_wal_pair(
        tmp_path,
        legacy_db,
        baseline_row=("600519", "legacy-record"),
        wal_only_row=("000001", "legacy-wal-record"),
    )
    with closing(sqlite3.connect(legacy_db)) as src, closing(sqlite3.connect(snapshot)) as dst:
        src.backup(dst)
        assert dst.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    marker = data_dir / ".dsa-sqlite-pending-migration"
    marker.write_text(f"{stage_dir.name}/{snapshot.name}\n", encoding="utf-8")

    target = data_dir / "stock_analysis.db"
    orphan = data_dir / "stock_analysis.db-journal"
    if target_state == "already_published":
        os.link(snapshot, target)
    elif target_state == "desktop_published":
        desktop_snapshot = stage_dir / "verified.db"
        shutil.copy2(snapshot, desktop_snapshot)
        os.link(desktop_snapshot, target)
    elif target_state == "orphaned_journal":
        orphan.write_bytes(b"unrelated SQLite journal")
    else:
        initialized_db = stage_dir / "pre-migration.db" if target_state == "empty_already_set_aside" else target
        with closing(sqlite3.connect(initialized_db)) as conn, conn:
            conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
            conn.execute('CREATE TABLE "screening ""history""" (result TEXT)')
            if target_state == "populated":
                conn.execute("INSERT INTO analysis_history VALUES ('600519', 'target-record')")
    original_target = target.read_bytes() if target.exists() else None
    original_snapshot = snapshot.read_bytes()

    fake_bin = tmp_path / "bin"
    _write_fake_macos_installer_env(fake_bin, trace_log=tmp_path / "trace.log")
    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data)},
    )

    if target_state in {"populated", "orphaned_journal"}:
        assert res.returncode != 0
        assert str(snapshot.name) in res.stderr
        assert marker.is_file()
        assert snapshot.read_bytes() == original_snapshot
        assert (current_app / "KEEP_CURRENT").is_file()
        if target_state == "populated":
            assert "could not be confirmed empty" in res.stderr
            assert target.read_bytes() == original_target
            assert _read_sqlite_rows_and_integrity(target) == ([("600519", "target-record")], "ok")
        else:
            assert "sidecar" in res.stderr
            assert not target.exists()
            assert orphan.read_bytes() == b"unrelated SQLite journal"
    else:
        assert res.returncode == 0, res.stderr
        assert _read_sqlite_rows_and_integrity(target) == (
            [("000001", "legacy-wal-record"), ("600519", "legacy-record")],
            "ok",
        )
        assert not marker.exists()
        assert not stage_dir.exists()


def test_macos_install_script_resnapshots_legacy_db_after_pre_swap_interruption(tmp_path: Path) -> None:
    install_dir = tmp_path / "Applications"
    prev_bundle = install_dir / ".Daily Stock Analysis.app.previous.99999"
    legacy_db = prev_bundle / "Contents" / "MacOS" / "data" / "stock_analysis.db"
    legacy_db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(legacy_db)) as conn, conn:
        conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
        conn.execute("INSERT INTO analysis_history VALUES ('600519', 'before-interruption')")

    user_data = tmp_path / "UserData"
    stage_dir = user_data / "data" / ".dsa-sqlite-migrate.interrupted"
    stage_dir.mkdir(parents=True)
    shutil.copy2(legacy_db, stage_dir / "stock_analysis.db")
    marker = stage_dir.parent / ".dsa-sqlite-pending-migration"
    marker.write_text(f"{stage_dir.name}/stock_analysis.db\n", encoding="utf-8")
    args = ["--dir", _bash_path(install_dir), "--no-open"]
    env = {"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data)}

    first_bin = tmp_path / "bin_bad_download"
    _write_fake_macos_installer_env(first_bin, trace_log=tmp_path / "bad.log", sha_override="0" * 64)
    failed = _run_installer(first_bin, args, extra_env=env)
    assert failed.returncode != 0
    assert "SHA-256 mismatch" in failed.stderr
    target = stage_dir.parent / "stock_analysis.db"
    assert not target.exists()

    restored_db = install_dir / "Daily Stock Analysis.app" / legacy_db.relative_to(prev_bundle)
    assert restored_db.is_file()
    with closing(sqlite3.connect(restored_db)) as conn, conn:
        conn.execute("INSERT INTO analysis_history VALUES ('000001', 'after-interruption')")

    second_bin = tmp_path / "bin_good_download"
    _write_fake_macos_installer_env(second_bin, trace_log=tmp_path / "good.log")
    retried = _run_installer(second_bin, args, extra_env=env)
    assert retried.returncode == 0, retried.stderr
    assert _read_sqlite_rows_and_integrity(target) == (
        [("000001", "after-interruption"), ("600519", "before-interruption")],
        "ok",
    )


def test_macos_install_script_rechecks_running_app_before_swap_and_enforces_lock_and_rollback(
    tmp_path: Path,
) -> None:
    # 1) App launched during download is caught before TARGET_APP is touched.
    fake_bin = tmp_path / "bin_mid"
    trace_log = tmp_path / "trace_mid.log"
    install_dir = tmp_path / "Applications_mid"
    install_dir.mkdir()
    existing_app = install_dir / "Daily Stock Analysis.app"
    existing_app.mkdir()
    (existing_app / "KEEP_OLD").write_text("alive", encoding="utf-8")

    _write_fake_macos_installer_env(
        fake_bin,
        app_starts_after_download=True,
        trace_log=trace_log,
    )
    res_mid = _run_installer(fake_bin, ["--dir", _bash_path(install_dir), "--no-open"])
    assert res_mid.returncode != 0
    assert "currently running" in res_mid.stderr
    assert (existing_app / "KEEP_OLD").read_text(encoding="utf-8") == "alive"

    # 2) Active install lock prevents concurrent installation and leaves lock intact.
    lock_dir = install_dir / ".Daily Stock Analysis.app.install.lock"
    lock_dir.mkdir()
    fake_bin_lock = tmp_path / "bin_lock"
    _write_fake_macos_installer_env(fake_bin_lock, trace_log=tmp_path / "trace_lock.log")
    res_lock = _run_installer(fake_bin_lock, ["--dir", _bash_path(install_dir), "--no-open"])
    assert res_lock.returncode != 0
    assert "already in progress" in res_lock.stderr
    assert lock_dir.is_dir()

    # 3) Interrupted/failed final swap restores backup app via cleanup trap.
    fake_bin_fail_mv = tmp_path / "bin_mv"
    install_dir_rb = tmp_path / "Applications_rb"
    install_dir_rb.mkdir()
    existing_rb = install_dir_rb / "Daily Stock Analysis.app"
    existing_rb.mkdir()
    (existing_rb / "ORIGINAL_VERSION").write_text("v1", encoding="utf-8")

    _write_fake_macos_installer_env(fake_bin_fail_mv, trace_log=tmp_path / "trace_rb.log")
    _write_exec(
        fake_bin_fail_mv / "mv",
        """#!/usr/bin/env bash
if [[ "$1" == *".installing."* ]]; then
  exit 1
fi
PATH="${PATH#*:}" exec mv "$@"
""",
    )
    res_rb = _run_installer(fake_bin_fail_mv, ["--dir", _bash_path(install_dir_rb), "--no-open"])
    assert res_rb.returncode != 0
    assert (existing_rb / "ORIGINAL_VERSION").read_text(encoding="utf-8") == "v1"
    assert not (install_dir_rb / ".Daily Stock Analysis.app.install.lock").exists()


def test_macos_install_script_migrates_wal_via_bundled_helper_without_host_sqlite3_or_python(
    tmp_path: Path,
) -> None:
    """Verify install-macos.sh uses the bundled backend helper when host sqlite3/python3 fail (OR-COM-cd718f96)."""
    fake_bin = tmp_path / "bin_no_host_tools"
    trace_log = tmp_path / "trace.log"
    helper_trace = tmp_path / "helper_trace.log"
    install_dir = tmp_path / "Applications"
    user_data = tmp_path / "UserData"
    install_dir.mkdir()
    user_data.mkdir()

    existing_app = install_dir / "Daily Stock Analysis.app"
    legacy_db = existing_app / "Contents" / "MacOS" / "data" / "stock_analysis.db"
    _create_uncheckpointed_wal_pair(
        tmp_path / "seed",
        legacy_db,
        baseline_row=("600519", "base-row"),
        wal_only_row=("000001", "wal-only-row"),
    )

    _write_fake_macos_installer_env(fake_bin, trace_log=trace_log)

    # Make host sqlite3 and python3 unconditionally fail so ONLY the bundled helper can succeed.
    for blocked in ("sqlite3", "python3"):
        _write_exec(
            fake_bin / blocked,
            f"""#!/usr/bin/env bash
printf 'blocked_host_%s %s\\n' {shlex.quote(blocked)} "$*" >> {shlex.quote(_bash_path(helper_trace))}
exit 127
""",
        )

    # Inject a bundled backend helper inside the mounted DMG .app that invokes repo main.py.
    real_python = _bash_path(Path(sys.executable))
    main_py_posix = _bash_path(REPO_ROOT / "main.py")
    hdiutil_path = fake_bin / "hdiutil"
    hdiutil_text = hdiutil_path.read_text(encoding="utf-8")
    helper_snippet = f"""  mkdir -p "${{mountpoint}}/Daily Stock Analysis.app/Contents/Resources/backend/stock_analysis"
  cat > "${{mountpoint}}/Daily Stock Analysis.app/Contents/Resources/backend/stock_analysis/stock_analysis" <<'HELPER_EOF'
#!/usr/bin/env bash
printf 'bundled_helper mode=%s empty=%s args=%s\\n' "${{DSA_SQLITE_BACKUP_HELPER:-0}}" "${{DSA_SQLITE_EMPTY_CHECK_HELPER:-0}}" "$*" >> {shlex.quote(_bash_path(helper_trace))}
if [[ -x /usr/bin/python3 ]]; then
  exec /usr/bin/python3 {shlex.quote(main_py_posix)} "$@"
fi
exec {shlex.quote(real_python)} {shlex.quote(main_py_posix)} "$@"
HELPER_EOF
  chmod +x "${{mountpoint}}/Daily Stock Analysis.app/Contents/Resources/backend/stock_analysis/stock_analysis"
"""
    hdiutil_path.write_text(
        hdiutil_text.replace(
            '  chmod +x "${mountpoint}/Daily Stock Analysis.app/Contents/MacOS/Daily Stock Analysis"\n',
            '  chmod +x "${mountpoint}/Daily Stock Analysis.app/Contents/MacOS/Daily Stock Analysis"\n' + helper_snippet,
        ),
        encoding="utf-8",
        newline="\n",
    )

    res = _run_installer(
        fake_bin,
        ["--dir", _bash_path(install_dir), "--no-open"],
        extra_env={"DSA_MACOS_USER_DATA_DIR": _bash_path(user_data)},
    )
    assert res.returncode == 0, res.stderr
    helper_log = helper_trace.read_text(encoding="utf-8")
    assert "bundled_helper mode=1 empty=0 args=--dsa-internal-sqlite-helper" in helper_log
    assert "blocked_host_sqlite3" not in helper_log
    assert "blocked_host_python3" not in helper_log

    target_db = user_data / "data" / "stock_analysis.db"
    assert target_db.is_file()
    assert _read_sqlite_rows_and_integrity(target_db) == (
        [("000001", "wal-only-row"), ("600519", "base-row")],
        "ok",
    )

    # Also verify main.py DSA_SQLITE_EMPTY_CHECK_HELPER=1 directly on empty vs non-empty DBs.
    empty_db = tmp_path / "empty.db"
    with closing(sqlite3.connect(empty_db)) as conn, conn:
        conn.execute("CREATE TABLE analysis_history (code TEXT, summary TEXT)")
    empty_res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "main.py"), "--dsa-internal-sqlite-helper"],
        env={**os.environ, "DSA_SQLITE_EMPTY_CHECK_HELPER": "1", "DSA_SQLITE_CHECK_DB": str(empty_db)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert empty_res.returncode == 0, empty_res.stderr
    assert empty_res.stdout.strip() == "DSA_SQLITE_EMPTY_CHECK_OK:empty"

    non_empty_res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "main.py"), "--dsa-internal-sqlite-helper"],
        env={**os.environ, "DSA_SQLITE_EMPTY_CHECK_HELPER": "1", "DSA_SQLITE_CHECK_DB": str(target_db)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert non_empty_res.returncode == 10, non_empty_res.stderr
    assert non_empty_res.stdout.strip() == "DSA_SQLITE_EMPTY_CHECK_OK:non_empty"
