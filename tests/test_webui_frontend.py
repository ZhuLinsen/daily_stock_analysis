import json
import logging
import os

import src.webui_frontend as webui_frontend


def test_standalone_webui_preserves_api_bindings_and_documents_differences(monkeypatch, capsys, caplog):
    import webui

    monkeypatch.delenv("WEBUI_HOST", raising=False)
    monkeypatch.delenv("WEBUI_PORT", raising=False)
    monkeypatch.setenv("API_HOST", "127.0.0.2")
    monkeypatch.setenv("API_PORT", "8888")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("src.config.setup_env", lambda: None)
    monkeypatch.setattr("src.logging_config.setup_logging", lambda **kwargs: None)
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: calls.append((app, kw)))
    with caplog.at_level(logging.INFO, logger="webui"):
        assert webui.main() == 0
    assert calls[0][1]["host"] == "127.0.0.2"
    assert calls[0][1]["port"] == 8888
    output = capsys.readouterr().out
    assert "独立前台 ASGI 兼容入口" in output
    assert "已弃用" not in output
    assert "deprecated" not in caplog.text.lower()
    for token in ("API_HOST/API_PORT", "SCHEDULE_RUN_IMMEDIATELY", "SIGTERM", "GITHUB_ACTIONS"):
        assert token in output
        assert token in caplog.text


def _prepare_fake_repo(tmp_path, monkeypatch):
    repo_root = tmp_path / "repo"
    module_path = repo_root / "src" / "webui_frontend.py"
    module_path.parent.mkdir(parents=True)
    module_path.touch()
    monkeypatch.setattr(webui_frontend, "__file__", str(module_path))
    return repo_root


def _create_full_static(repo_root):
    """Create static/index.html + static/assets/*.js/.css (complete build)."""
    static_dir = repo_root / "static"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("<!doctype html>", encoding="utf-8")
    (assets_dir / "index-abc123.js").write_text("/* js */", encoding="utf-8")
    (assets_dir / "index-abc123.css").write_text("/* css */", encoding="utf-8")
    return static_dir


def _create_frontend_source(repo_root):
    frontend_dir = repo_root / "apps" / "dsa-web"
    source_dir = frontend_dir / "src"
    source_dir.mkdir(parents=True)
    (frontend_dir / "package.json").write_text('{"version":"0.0.0"}', encoding="utf-8")
    (source_dir / "main.ts").write_text("export const value = 1;\n", encoding="utf-8")
    return frontend_dir


def _write_build_metadata(static_dir, source_fingerprint):
    (static_dir / "build-info.json").write_text(
        json.dumps({"schemaVersion": 1, "sourceFingerprint": source_fingerprint}),
        encoding="utf-8",
    )


def test_prepare_webui_frontend_assets_reuses_prebuilt_static_without_source(tmp_path, monkeypatch, caplog):
    repo_root = _prepare_fake_repo(tmp_path, monkeypatch)
    _create_full_static(repo_root)

    monkeypatch.delenv("WEBUI_AUTO_BUILD", raising=False)
    monkeypatch.delenv("WEBUI_FORCE_BUILD", raising=False)
    monkeypatch.setattr(webui_frontend.shutil, "which", lambda _: None)

    with caplog.at_level(logging.INFO):
        assert webui_frontend.prepare_webui_frontend_assets() is True

    assert "Found reusable frontend static artifacts" in caplog.text
    assert "Frontend project not found; cannot auto-build" not in caplog.text
    assert "npm not found; cannot auto-build frontend" not in caplog.text
    assert "is missing or has no CSS/JS files" not in caplog.text


def test_prepare_webui_frontend_assets_fails_without_static_or_source(tmp_path, monkeypatch, caplog):
    _prepare_fake_repo(tmp_path, monkeypatch)

    monkeypatch.delenv("WEBUI_AUTO_BUILD", raising=False)
    monkeypatch.delenv("WEBUI_FORCE_BUILD", raising=False)

    with caplog.at_level(logging.WARNING):
        assert webui_frontend.prepare_webui_frontend_assets() is False

    assert "Frontend project not found; cannot auto-build" in caplog.text


def test_prepare_webui_frontend_assets_warns_when_assets_missing(tmp_path, monkeypatch, caplog):
    """index.html 存在但 static/assets/ 缺失时应发出 WebUI 显示异常警告（Issue #944）。"""
    repo_root = _prepare_fake_repo(tmp_path, monkeypatch)
    static_index = repo_root / "static" / "index.html"
    static_index.parent.mkdir(parents=True)
    static_index.write_text("<!doctype html>", encoding="utf-8")
    # No assets directory created — simulates incomplete/broken build

    monkeypatch.delenv("WEBUI_AUTO_BUILD", raising=False)
    monkeypatch.delenv("WEBUI_FORCE_BUILD", raising=False)
    monkeypatch.setattr(webui_frontend.shutil, "which", lambda _: None)

    with caplog.at_level(logging.WARNING):
        result = webui_frontend.prepare_webui_frontend_assets()

    assert result is True  # function still returns True (index.html present)
    assert "is missing or has no CSS/JS files" in caplog.text
    assert "WebUI will render without styles/scripts" in caplog.text


def test_prepare_webui_frontend_assets_auto_build_disabled_warns_when_assets_missing(tmp_path, monkeypatch, caplog):
    """WEBUI_AUTO_BUILD=false 且 assets 缺失时也应发出警告。"""
    repo_root = _prepare_fake_repo(tmp_path, monkeypatch)
    static_index = repo_root / "static" / "index.html"
    static_index.parent.mkdir(parents=True)
    static_index.write_text("<!doctype html>", encoding="utf-8")
    # No assets directory — simulates state where only index.html exists

    monkeypatch.setenv("WEBUI_AUTO_BUILD", "false")
    monkeypatch.delenv("WEBUI_FORCE_BUILD", raising=False)

    with caplog.at_level(logging.WARNING):
        result = webui_frontend.prepare_webui_frontend_assets()

    assert result is True  # index.html present, still returns True
    assert "is missing or has no CSS/JS files" in caplog.text


def test_needs_frontend_build_uses_content_fingerprint_when_mtime_is_preserved(tmp_path):
    repo_root = tmp_path / "repo"
    frontend_dir = _create_frontend_source(repo_root)
    static_dir = _create_full_static(repo_root)
    source_file = frontend_dir / "src" / "main.ts"
    source_fingerprint = webui_frontend._calculate_source_fingerprint(frontend_dir)
    _write_build_metadata(static_dir, source_fingerprint)

    needs_build, _ = webui_frontend._needs_frontend_build(frontend_dir, force_build=False)
    assert needs_build is False

    source_file.write_text("export const value = 2;\n", encoding="utf-8")
    # Simulate rsync -a preserving a timestamp older than the existing bundle.
    os.utime(source_file, (1, 1))
    needs_build, _ = webui_frontend._needs_frontend_build(frontend_dir, force_build=False)
    assert needs_build is True


def test_needs_frontend_build_rebuilds_legacy_artifact_once(tmp_path):
    repo_root = tmp_path / "repo"
    frontend_dir = _create_frontend_source(repo_root)
    _create_full_static(repo_root)

    needs_build, _ = webui_frontend._needs_frontend_build(frontend_dir, force_build=False)

    assert needs_build is True


def test_dependency_install_uses_content_fingerprint_when_mtime_is_preserved(tmp_path):
    frontend_dir = _create_frontend_source(tmp_path / "repo")
    lock_file = frontend_dir / "package-lock.json"
    lock_file.write_text('{"lockfileVersion":3,"packages":{}}', encoding="utf-8")
    node_modules = frontend_dir / "node_modules"
    node_modules.mkdir()
    webui_frontend._write_installed_dependency_fingerprint(frontend_dir)

    assert webui_frontend._needs_dependency_install(
        frontend_dir,
        frontend_dir / "package.json",
        lock_file,
        force_build=False,
    ) is False

    lock_file.write_text('{"lockfileVersion":3,"packages":{"node_modules/new":{}}}', encoding="utf-8")
    os.utime(lock_file, (1, 1))

    assert webui_frontend._needs_dependency_install(
        frontend_dir,
        frontend_dir / "package.json",
        lock_file,
        force_build=False,
    ) is True


def test_source_input_discovery_errors_fall_back_without_aborting(tmp_path, monkeypatch, caplog):
    frontend_dir = _create_frontend_source(tmp_path / "repo")

    def raise_permission_error(_frontend_dir):
        raise PermissionError("unreadable source directory")

    monkeypatch.setattr(webui_frontend, "_collect_build_input_files", raise_permission_error)

    with caplog.at_level(logging.WARNING):
        assert webui_frontend._calculate_source_fingerprint(frontend_dir) is None

    assert "falling back to mtime check" in caplog.text


def test_undecodable_build_metadata_is_treated_as_stale(tmp_path, monkeypatch, caplog):
    repo_root = _prepare_fake_repo(tmp_path, monkeypatch)
    frontend_dir = _create_frontend_source(repo_root)
    static_dir = _create_full_static(repo_root)
    (static_dir / "build-info.json").write_bytes(b"\xff\xfe\x00broken")

    needs_build, _ = webui_frontend._needs_frontend_build(frontend_dir, force_build=False)
    assert needs_build is True

    monkeypatch.setenv("WEBUI_AUTO_BUILD", "false")
    with caplog.at_level(logging.WARNING):
        assert webui_frontend.prepare_webui_frontend_assets() is True

    assert "WebUI source differs from existing static artifacts" in caplog.text


def test_has_static_assets_returns_false_for_missing_dir(tmp_path):
    assert webui_frontend._has_static_assets(tmp_path / "nonexistent") is False


def test_has_static_assets_returns_false_for_empty_assets(tmp_path):
    (tmp_path / "assets").mkdir()
    assert webui_frontend._has_static_assets(tmp_path) is False


def test_has_static_assets_returns_true_when_js_present(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "main.js").write_text("", encoding="utf-8")
    assert webui_frontend._has_static_assets(tmp_path) is True


def test_has_static_assets_returns_true_when_css_present(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "style.css").write_text("", encoding="utf-8")
    assert webui_frontend._has_static_assets(tmp_path) is True
