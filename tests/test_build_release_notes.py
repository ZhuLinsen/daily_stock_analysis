from __future__ import annotations

import importlib.util
import io
import json
import logging
import urllib.error
from pathlib import Path

import pytest
import yaml


ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT_DIR / ".github" / "scripts" / "build_release_notes.py"
RELEASE_WORKFLOW_PATH = ROOT_DIR / ".github" / "workflows" / "release.yml"


def _load_release_notes_module():
    spec = importlib.util.spec_from_file_location("build_release_notes", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _JsonResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def __enter__(self) -> io.StringIO:
        return io.StringIO(json.dumps(self._payload))

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def test_github_login_from_pr_returns_successful_author(monkeypatch) -> None:
    module = _load_release_notes_module()

    def fake_urlopen(request, timeout):
        return _JsonResponse({"user": {"login": "octocat"}})

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    assert module._github_login_from_pr("owner/repo", "token", "123") == "octocat"


def test_github_login_from_pr_expected_degrades_without_warning(caplog) -> None:
    module = _load_release_notes_module()

    with caplog.at_level(logging.WARNING, logger=module.LOGGER.name):
        assert module._github_login_from_pr("owner/repo", "", "124") is None

    assert not caplog.records


def test_github_login_from_pr_404_degrades_without_warning(monkeypatch, caplog) -> None:
    module = _load_release_notes_module()

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            url=request.full_url,
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    with caplog.at_level(logging.WARNING, logger=module.LOGGER.name):
        assert module._github_login_from_pr("owner/repo", "token", "125") is None

    assert not caplog.records


def test_github_login_from_pr_http_error_warns_with_pr_and_exception_type(
    monkeypatch,
    caplog,
) -> None:
    module = _load_release_notes_module()

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            url=request.full_url,
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    with caplog.at_level(logging.WARNING, logger=module.LOGGER.name):
        assert module._github_login_from_pr("owner/repo", "secret-token", "126") is None

    assert "PR #126" in caplog.text
    assert "exception_type=HTTPError" in caplog.text
    assert "status=403" in caplog.text
    assert "secret-token" not in caplog.text


def test_github_login_from_pr_network_error_warns_with_pr_and_exception_type(
    monkeypatch,
    caplog,
) -> None:
    module = _load_release_notes_module()

    def fake_urlopen(request, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    with caplog.at_level(logging.WARNING, logger=module.LOGGER.name):
        assert module._github_login_from_pr("owner/repo", "secret-token", "127") is None

    assert "PR #127" in caplog.text
    assert "exception_type=URLError" in caplog.text
    assert "secret-token" not in caplog.text


def test_publish_uses_generated_notes_without_a_handwritten_version(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n\n## [1.0.0]\n- old item\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    monkeypatch.setattr(module, "_run_git", lambda *args: "v1.1.0\nv1.0.0")
    monkeypatch.setattr(module, "_contributors", lambda previous, tag: ["@octocat"])

    def generate(command, **kwargs):
        assert command[:5] == ["gh", "api", "--method", "POST", "repos/{owner}/{repo}/releases/generate-notes"]
        assert "tag_name=v1.1.0" in command and "previous_tag_name=v1.0.0" in command
        return "## What's Changed\n### Bug Fixes\n* Fixed source links (#2550)\n"

    monkeypatch.setattr(module.subprocess, "check_output", generate)
    body = module.build("v1.1.0")
    assert "Fixed source links (#2550)" in body and "@octocat" in body
    assert "old item" not in body and "See the changelog" not in body


def test_first_release_has_no_previous_tag(monkeypatch):
    module = _load_release_notes_module()
    monkeypatch.setattr(module, "_run_git", lambda *args: "v2.0.0\nv1.0.0\nv0.9.0-beta")
    assert module._previous_tag("v1.0.0") == ""


def test_highlights_strips_conventional_prefixes_including_improve() -> None:
    module = _load_release_notes_module()
    section = "### 发布亮点\n- feat: 新增行情\n- improve: 优化体验\n- fix: 修复告警\n"
    assert module._highlights(section) == ["新增行情", "优化体验", "修复告警"]


def test_changelog_text_reads_tagged_revision_for_default_changelog(monkeypatch) -> None:
    module = _load_release_notes_module()
    monkeypatch.setattr(
        module,
        "_run_git",
        lambda *args: "## [3.36.0]\n### 发布亮点\n- improve: 优化体验\n"
        if args == ("show", "v3.36.0:docs/CHANGELOG.md")
        else pytest.fail(f"unexpected git args: {args}"),
    )
    assert "### 发布亮点" in module._changelog_text("v3.36.0")


def test_archive_keeps_published_edits_and_moves_only_released_pending_items(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    tagged = "# Changelog\n\n## [Unreleased]\n\n- [修复] legacy\n\n## [1.0.0]\n\nOld notes.\n"
    changelog.write_text(tagged.replace("legacy", "legacy\n- [改进] later"), encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    git_output = {
        ("tag", "--merged", "v1.1.0", "--sort=-v:refname"): "v1.1.0\nv1.0.0",
        ("show", "v1.1.0:docs/CHANGELOG.md"): tagged,
        ("show", "v1.0.0:docs/CHANGELOG.md"): tagged.replace("- [修复] legacy\n", ""),
    }
    monkeypatch.setattr(module, "_run_git", lambda *args: git_output[args])
    published = {"isDraft": False, "publishedAt": "2026-11-19T03:00:00Z", "body": "## v1.1.0\r\n\r\nEdited on GitHub."}
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args, **kwargs: json.dumps(published))
    module.archive_release("v1.1.0")
    archived = changelog.read_text(encoding="utf-8")
    assert "## [1.1.0] - 2026-11-19" in archived
    assert module._section_for(archived, "Unreleased") == "- [改进] later"
    assert module._section_for(archived, "1.1.0") == "Edited on GitHub.\n\n### 补充说明\n\n- [修复] legacy"
    assert module._section_for(archived, "1.0.0") == "Old notes."
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: pytest.fail("archive already exists"))
    module.archive_release("v1.1.0")
    assert changelog.read_text(encoding="utf-8") == archived


def test_archive_rejects_a_draft_without_changing_the_file(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: json.dumps(
        {"body": "unfinished", "publishedAt": None, "isDraft": True}
    ))
    with pytest.raises(ValueError, match="published"):
        module.archive_release("v1.1.0")
    assert changelog.read_text(encoding="utf-8") == "## [Unreleased]\n"


def test_archiving_out_of_order_keeps_comparison_and_reference_links(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    repo = "https://github.com/owner/project"
    changelog.write_text(f"## [1.1.0] - earlier\n\nExisting.\n\n[Unreleased]: {repo}/compare/v1.1.0...HEAD\n",
                         encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def published(command, **kwargs):
        return json.dumps({"isDraft": False, "publishedAt": "2026-11-19", "body": "notes",
                           "url": f"{repo}/releases/tag/{command[3]}"})

    monkeypatch.setattr(module.subprocess, "check_output", published)
    module.archive_release("v1.2.0")
    module.archive_release("v1.0.0")
    archived = changelog.read_text(encoding="utf-8")
    assert archived.index("## [1.2.0]") < archived.index("## [1.1.0]") < archived.index("## [1.0.0]")
    assert archived.index("## [1.0.0]") < archived.index("[Unreleased]:")
    assert f"[Unreleased]: {repo}/compare/v1.2.0...HEAD" in archived
    assert f"[1.2.0]: {repo}/releases/tag/v1.2.0" in archived
    assert f"[1.0.0]: {repo}/releases/tag/v1.0.0" in archived


@pytest.mark.parametrize("order", [("v3.35.2", "v3.35.1"), ("v3.35.1", "v3.35.2")])
def test_archive_assigns_pending_entries_to_their_release_interval(monkeypatch, tmp_path, order):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    repo = "https://github.com/owner/project"
    base = f"\n## [3.35.0]\n\nExisting notes.\n\n[Unreleased]: {repo}/compare/v3.35.0...HEAD\n"
    earlier = "## [Unreleased]\n\n- earlier release item\n- unedited release item\n"
    newer = earlier + "- newer release item\n"
    current = newer.replace("unedited", "edited after both tags")
    changelog.write_text(current + "- future release item\n" + base, encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    git_output = {
        ("tag", "--merged", "v3.35.1", "--sort=-v:refname"): "v3.35.1\nv3.35.0",
        ("tag", "--merged", "v3.35.2", "--sort=-v:refname"): "v3.35.2\nv3.35.1\nv3.35.0",
        ("show", "v3.35.0:docs/CHANGELOG.md"): "## [Unreleased]\n" + base,
        ("show", "v3.35.1:docs/CHANGELOG.md"): earlier + base,
        ("show", "v3.35.2:docs/CHANGELOG.md"): newer + base,
    }
    monkeypatch.setattr(module, "_run_git", lambda *args: git_output[args])

    def published(command, **kwargs):
        return json.dumps({"isDraft": False, "publishedAt": "2026-11-19", "body": "Published notes.",
                           "url": f"{repo}/releases/tag/{command[3]}"})

    monkeypatch.setattr(module.subprocess, "check_output", published)
    module.archive_release(order[0])
    pending = module._section_for(changelog.read_text(encoding="utf-8"), "Unreleased")
    assert pending == {
        "v3.35.1": "- edited after both tags release item\n- newer release item\n- future release item",
        "v3.35.2": "- earlier release item\n- edited after both tags release item\n- future release item",
    }[order[0]]
    module.archive_release(order[1])

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "Unreleased") == "- edited after both tags release item\n- future release item"
    assert module._section_for(archived, "3.35.1") == "Published notes.\n\n### 补充说明\n\n- earlier release item"
    assert module._section_for(archived, "3.35.2") == "Published notes.\n\n### 补充说明\n\n- newer release item"
    assert f"[Unreleased]: {repo}/compare/v3.35.2...HEAD" in archived
    module.archive_release(order[0])
    module.archive_release(order[1])
    assert changelog.read_text(encoding="utf-8") == archived


def test_archive_only_removes_entries_from_the_unreleased_section(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    tagged = "# Changelog\n\n- repeated item\n\n## [Unreleased]\n\n- repeated item\n"
    changelog.write_text(tagged, encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    git_output = {
        ("tag", "--merged", "v1.0.0", "--sort=-v:refname"): "v1.0.0",
        ("show", "v1.0.0:docs/CHANGELOG.md"): tagged,
    }
    monkeypatch.setattr(module, "_run_git", lambda *args: git_output[args])
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args, **kwargs: json.dumps({
        "isDraft": False, "publishedAt": "2026-11-19", "body": "Published notes.",
    }))

    module.archive_release("v1.0.0")

    archived = changelog.read_text(encoding="utf-8")
    assert archived.startswith("# Changelog\n\n- repeated item\n\n## [Unreleased]\n\n")
    assert module._section_for(archived, "Unreleased") == ""
    assert module._section_for(archived, "1.0.0") == "Published notes.\n\n### 补充说明\n\n- repeated item"


def test_archive_matches_tagged_bullets_without_stripping_markdown_whitespace(monkeypatch, tmp_path):
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    tagged = "## [Unreleased]\n\n- released item  \n"
    changelog.write_text(tagged + "- later item  \n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def command_output(command, **kwargs):
        if command[0] == "gh":
            return json.dumps({"isDraft": False, "publishedAt": "2026-11-19", "body": "Published notes."})
        if command[1] == "tag":
            return "v1.0.0\n"
        assert command == ["git", "show", "v1.0.0:docs/CHANGELOG.md"]
        return tagged

    monkeypatch.setattr(module.subprocess, "check_output", command_output)
    module.archive_release("v1.0.0")

    archived = changelog.read_text(encoding="utf-8")
    assert archived.startswith("## [Unreleased]\n\n- later item  \n\n## [1.0.0]")
    assert archived.endswith("### 补充说明\n\n- released item  \n\n")


def test_build_includes_download_matrix_matching_release_workflow_contract(monkeypatch, tmp_path) -> None:
    module = _load_release_notes_module()
    workflow_text = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    macos_matrix = workflow["jobs"]["desktop-macos"]["strategy"]["matrix"]["include"]
    assert {entry["arch"] for entry in macos_matrix} == {"arm64", "x64"}
    assert 'daily-stock-analysis-windows-installer-$env:RELEASE_TAG.exe' in workflow_text
    assert 'daily-stock-analysis-windows-noinstall-$env:RELEASE_TAG.zip' in workflow_text
    assert 'daily-stock-analysis-macos-${{ matrix.arch }}-${RELEASE_TAG}.dmg' in workflow_text
    assert "sha256sum * > SHA256SUMS.txt" in workflow_text

    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [3.37.0]\n### 发布亮点\n- feat: 新增下载矩阵\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    monkeypatch.setattr(module, "_run_git", lambda *args: "v3.37.0\nv3.36.0")
    monkeypatch.setattr(module, "_contributors", lambda previous, tag: ["@octocat"])
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *args, **kwargs: "## What's Changed\n* Added desktop matrix (#2873)\n",
    )
    monkeypatch.setenv("GITHUB_REPOSITORY", "ZhuLinsen/daily_stock_analysis")

    body = module.build("v3.37.0")

    expected_assets = [
        "daily-stock-analysis-windows-installer-v3.37.0.exe",
        "daily-stock-analysis-windows-noinstall-v3.37.0.zip",
        "daily-stock-analysis-macos-arm64-v3.37.0.dmg",
        "daily-stock-analysis-macos-x64-v3.37.0.dmg",
        "SHA256SUMS.txt",
    ]
    for asset in expected_assets:
        expected_link = (
            f"[`{asset}`](https://github.com/ZhuLinsen/daily_stock_analysis/releases/download/v3.37.0/{asset})"
        )
        assert expected_link in body

    assert "latest.yml" not in body
    assert ".blockmap" not in body
    assert body.index("## v3.37.0") < body.index("### Downloads") < body.index("### Highlights")
    assert body.index("### Highlights") < body.index("## What's Changed") < body.index("### Contributors")


@pytest.mark.parametrize("raw_repo", [None, "", "   ", "../bad", "bad repo/name", "invalid-repo-name"])
def test_build_download_matrix_falls_back_to_plain_filenames_without_valid_repo(
    monkeypatch,
    tmp_path,
    raw_repo,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def fake_git(*args: str) -> str:
        if args == ("tag", "--merged", "v1.2.0", "--sort=-v:refname"):
            return "v1.2.0\nv1.1.0"
        if args == ("log", "--format=%s", "v1.1.0..v1.2.0"):
            return "feat: add release matrix (#2873)"
        if args == ("log", "--format=%an <%ae>", "v1.1.0..v1.2.0"):
            return "octocat <1+octocat@users.noreply.github.com>"
        raise AssertionError(f"unexpected git args: {args}")

    monkeypatch.setattr(module, "_run_git", fake_git)
    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("urlopen must not be called with unset/invalid GITHUB_REPOSITORY"),
    )
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *args, **kwargs: "## What's Changed\n* Improved release notes (#2873)\n",
    )
    if raw_repo is None:
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    else:
        monkeypatch.setenv("GITHUB_REPOSITORY", raw_repo)

    body = module.build("v1.2.0")

    assert "### Downloads" in body
    assert "@octocat" in body
    assert "/releases/download/" not in body
    for asset in (
        "daily-stock-analysis-windows-installer-v1.2.0.exe",
        "daily-stock-analysis-windows-noinstall-v1.2.0.zip",
        "daily-stock-analysis-macos-arm64-v1.2.0.dmg",
        "daily-stock-analysis-macos-x64-v1.2.0.dmg",
        "SHA256SUMS.txt",
    ):
        assert f"| `{asset}` |" in body
    assert "latest.yml" not in body
    assert ".blockmap" not in body
    with pytest.raises(ValueError, match="Unsupported release tag"):
        module._version("v١.٢.٣")


def test_archive_strips_generated_downloads_section_and_preserves_other_sections(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    repo = "https://github.com/owner/project"
    changelog = tmp_path / "CHANGELOG.md"
    tagged_changelog = (
        "# Changelog\n\n## [Unreleased]\n\n- [新功能] 已发布条目\n\n"
        "## [1.0.0]\n\n### 发布亮点\n\n- 旧版本说明\n\n"
        f"[Unreleased]: {repo}/compare/v1.0.0...HEAD\n"
    )
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/project")

    git_output = {
        ("tag", "--merged", "v1.1.0", "--sort=-v:refname"): "v1.1.0\nv1.0.0",
        ("show", "v1.1.0:docs/CHANGELOG.md"): tagged_changelog,
        ("show", "v1.0.0:docs/CHANGELOG.md"): tagged_changelog.replace("- [新功能] 已发布条目\n", ""),
    }
    monkeypatch.setattr(module, "_run_git", lambda *args: git_output[args])
    monkeypatch.setattr(module, "_contributors", lambda previous, tag: ["@octocat"])
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *args, **kwargs: "## What's Changed\n* Added download matrix (#2873)\n",
    )
    changelog.write_text("## [1.1.0]\n### 发布亮点\n- feat: 桌面端下载直链\n", encoding="utf-8")
    generated_body = module.build("v1.1.0")
    assert "### Downloads" in generated_body
    assert "### Highlights\n- 桌面端下载直链" in generated_body

    changelog.write_text(
        tagged_changelog.replace("- [新功能] 已发布条目\n", "- [新功能] 已发布条目\n- [改进] 未发布条目\n"),
        encoding="utf-8",
    )

    published = {
        "isDraft": False,
        "publishedAt": "2026-12-19T08:00:00Z",
        "body": generated_body.replace("\n", "\r\n"),
        "url": f"{repo}/releases/tag/v1.1.0",
    }
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args, **kwargs: json.dumps(published))

    module.archive_release("v1.1.0")

    archived = changelog.read_text(encoding="utf-8")
    assert "### Downloads" not in archived
    assert "release-downloads:" not in archived
    assert "SHA256SUMS.txt" not in archived
    assert "daily-stock-analysis-windows-installer-" not in archived
    assert module._section_for(archived, "Unreleased") == "- [改进] 未发布条目"
    assert module._section_for(archived, "1.1.0") == (
        "### Highlights\n"
        "- 桌面端下载直链\n\n"
        "## What's Changed\n"
        "* Added download matrix (#2873)\n\n"
        "### Contributors\n"
        "@octocat\n\n"
        "### 补充说明\n\n"
        "- [新功能] 已发布条目"
    )
    assert f"[Unreleased]: {repo}/compare/v1.1.0...HEAD" in archived
    assert f"[1.1.0]: {repo}/releases/tag/v1.1.0" in archived

    # Re-archiving must remain a no-op deduplicated by version header.
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: pytest.fail("should not refetch"))
    module.archive_release("v1.1.0")
    assert changelog.read_text(encoding="utf-8") == archived


def test_archive_strips_markerless_or_relocated_downloads_without_touching_unrelated_headings(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()

    markerless = (
        "\n".join(module._downloads_section("v1.2.0", repo="owner/project")[1:-1])
        + "\n\n## What's Changed\n* Preserved level-2 heading (#2873)"
    )
    assert module._strip_downloads_section(markerless, tag="v1.2.0") == (
        "## What's Changed\n* Preserved level-2 heading (#2873)"
    )

    relocated_with_trailing_spaces = (
        "### Highlights\n"
        "- Hard break preserved  \n\n"
        + "\n".join(module._downloads_section("v1.2.0", repo="owner/project"))
    )
    assert module._strip_downloads_section(relocated_with_trailing_spaces, tag="v1.2.0", repo="owner/project") == (
        "### Highlights\n- Hard break preserved  "
    )

    unrelated_downloads = "### Downloads\n- Added CSV report download endpoint (#9999)\n\n### Contributors\nMaintainers"
    assert module._strip_downloads_section(unrelated_downloads) == unrelated_downloads

    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    only_downloads = "## v1.2.0\n\n" + "\n".join(module._downloads_section("v1.2.0", repo="owner/project"))
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps({"isDraft": False, "publishedAt": "2026-12-19", "body": only_downloads}),
    )
    with pytest.raises(ValueError, match="published release notes"):
        module.archive_release("v1.2.0")
    assert changelog.read_text(encoding="utf-8") == "## [Unreleased]\n"


def test_archive_preserves_upgrade_note_after_markerless_matrix_table(monkeypatch, tmp_path) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    matrix_lines = module._downloads_section("v1.2.0", repo="owner/project")[1:-1]
    edited_release_body = "\n".join(
        [
            "## v1.2.0",
            "",
            *matrix_lines,
            "",
            "> Upgrade note: back up `.env` and `stock_analysis.db` before upgrading.",
            "",
            "## What's Changed",
            "* Fixed release archive safety (#2876)",
        ]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-19T09:00:00Z",
                "body": edited_release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    section = module._section_for(archived, "1.2.0")
    assert "| Platform | Architecture | Package | Download | Notes |" not in section
    assert "daily-stock-analysis-windows-installer-v1.2.0.exe" not in section
    assert section == (
        "### Downloads\n\n"
        "> Upgrade note: back up `.env` and `stock_analysis.db` before upgrading.\n\n"
        "## What's Changed\n"
        "* Fixed release archive safety (#2876)"
    )


def test_archive_stops_after_markers_and_preserves_separate_handwritten_downloads_section(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    release_body = "\n".join(
        [
            "## v1.2.0",
            "",
            *module._downloads_section("v1.2.0", repo="owner/project"),
            "",
            "### Highlights",
            "- Desktop packaging updates",
            "",
            "### Downloads",
            "Verify `daily-stock-analysis-windows-installer-v1.2.0.exe` against `SHA256SUMS.txt` and back up `.env` before upgrading.",
            "",
            "## What's Changed",
            "* Hardened archive stripping (#2876)",
        ]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-19T09:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    section = module._section_for(archived, "1.2.0")
    assert "release-downloads:" not in section
    assert "| Platform | Architecture | Package | Download | Notes |" not in section
    assert section == (
        "### Highlights\n"
        "- Desktop packaging updates\n\n"
        "### Downloads\n"
        "Verify `daily-stock-analysis-windows-installer-v1.2.0.exe` against `SHA256SUMS.txt` and back up `.env` before upgrading.\n\n"
        "## What's Changed\n"
        "* Hardened archive stripping (#2876)"
    )


def test_archive_preserves_historical_handwritten_downloads_mentioning_sha256sums(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    historical_body = (
        "## v1.0.5\n\n"
        "### Downloads\n\n"
        "- Download `daily-stock-analysis-windows-installer-v1.0.5.exe` from Assets.\n"
        "- Compare its hash with `SHA256SUMS.txt` and back up local settings before upgrading.\n\n"
        "## What's Changed\n"
        "* Legacy release notes (#2500)"
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-10-01T00:00:00Z",
                "body": historical_body,
                "url": "https://github.com/owner/project/releases/tag/v1.0.5",
            }
        ),
    )

    module.archive_release("v1.0.5")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.0.5") == (
        "### Downloads\n\n"
        "- Download `daily-stock-analysis-windows-installer-v1.0.5.exe` from Assets.\n"
        "- Compare its hash with `SHA256SUMS.txt` and back up local settings before upgrading.\n\n"
        "## What's Changed\n"
        "* Legacy release notes (#2500)"
    )


def test_archive_markerless_matrix_preserves_separate_rollback_table_with_backup_notes(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    markerless_v120_downloads = "\n".join(module._downloads_section("v1.2.0", repo="owner/project")[1:-1])
    rollback_table = "\n".join(
        [
            "### Rollback",
            "",
            "| Platform | Architecture | Package | Download | Notes |",
            "| --- | --- | --- | --- | --- |",
            (
                "| Windows | x64 | Installer (`.exe`) | "
                "[`daily-stock-analysis-windows-installer-v1.1.9.exe`]"
                "(https://github.com/owner/project/releases/download/v1.1.9/"
                "daily-stock-analysis-windows-installer-v1.1.9.exe) | "
                "Back up `.env` and `stock_analysis.db` before rolling back |"
            ),
        ]
    )
    release_body = "\n".join(
        [
            "## v1.2.0",
            "",
            markerless_v120_downloads,
            "",
            "## What's Changed",
            "* Release pipeline hardening (#2876)",
            "",
            rollback_table,
        ]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-20T01:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    section = module._section_for(archived, "1.2.0")
    assert "### Downloads" not in section
    assert "daily-stock-analysis-windows-installer-v1.2.0.exe" not in section
    assert section == f"## What's Changed\n* Release pipeline hardening (#2876)\n\n{rollback_table}"


def test_archive_preserves_handwritten_or_customized_downloads_tables(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    historical_table_section = "\n".join(
        [
            "### Downloads",
            "",
            "| Platform | Architecture | Package | Download | Notes |",
            "| --- | --- | --- | --- | --- |",
            (
                "| Windows | x64 | Installer (`.exe`) | "
                "`daily-stock-analysis-windows-installer-v1.0.8.exe` | "
                "Back up `.env` and `stock_analysis.db` before installing |"
            ),
            "",
            "## What's Changed",
            "* Historical desktop build (#2600)",
        ]
    )
    customized_notes_section = (
        "\n".join(module._downloads_section("v1.2.1", repo="owner/project")[1:-1]).replace(
            "Recommended, auto-update supported",
            "Recommended; back up `.env` and `stock_analysis.db` before upgrading",
        )
        + "\n\n## What's Changed\n* Custom download warning (#2876)"
    )

    payloads = {
        "v1.0.8": {
            "isDraft": False,
            "publishedAt": "2026-10-15T00:00:00Z",
            "body": f"## v1.0.8\n\n{historical_table_section}",
            "url": "https://github.com/owner/project/releases/tag/v1.0.8",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T02:00:00Z",
            "body": f"## v1.2.1\n\n{customized_notes_section}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    module.archive_release("v1.0.8")
    module.archive_release("v1.2.1")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.0.8") == historical_table_section
    assert module._section_for(archived, "1.2.1") == customized_notes_section


def test_archive_preserves_maintainer_edits_and_prose_inside_markers(monkeypatch, tmp_path) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    marked_custom_cell = "\n".join(module._downloads_section("v1.2.0", repo="owner/project")).replace(
        "Recommended, auto-update supported",
        "Recommended; back up `.env` and `stock_analysis.db` first",
    )
    marked_with_prose = "\n".join(
        [
            *module._downloads_section("v1.2.1", repo="owner/project")[:-1],
            "",
            "> Upgrade reminder: back up `.env` before installing v1.2.1.",
            module.DOWNLOADS_END_MARKER,
        ]
    )
    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T03:00:00Z",
            "body": f"## v1.2.0\n\n{marked_custom_cell}\n\n## What's Changed\n* Marked cell edit (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T04:00:00Z",
            "body": f"## v1.2.1\n\n{marked_with_prose}\n\n## What's Changed\n* Marked prose edit (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    module.archive_release("v1.2.0")
    module.archive_release("v1.2.1")

    archived = changelog.read_text(encoding="utf-8")
    section_120 = module._section_for(archived, "1.2.0")
    assert "release-downloads:" not in section_120
    assert "Recommended; back up `.env` and `stock_analysis.db` first" in section_120
    assert "## What's Changed\n* Marked cell edit (#2876)" in section_120

    section_121 = module._section_for(archived, "1.2.1")
    assert "release-downloads:" not in section_121
    assert "| Platform | Architecture | Package | Download | Notes |" not in section_121
    assert section_121 == (
        "### Downloads\n\n"
        "> Upgrade reminder: back up `.env` before installing v1.2.1.\n\n"
        "## What's Changed\n"
        "* Marked prose edit (#2876)"
    )


def test_archive_handles_malformed_nested_markers_and_fenced_code_examples(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    fenced_example = "\n".join(
        [
            "```markdown",
            *module._downloads_section("v1.2.0", repo="owner/project"),
            "```",
        ]
    )
    tilde_example = "\n".join(
        [
            "~~~md",
            *module._downloads_section("v1.2.0"),
            "~~~",
        ]
    )
    release_body = "\n".join(
        [
            "## v1.2.0",
            "",
            module.DOWNLOADS_START_MARKER,
            f"{module.DOWNLOADS_END_MARKER} Inline text next to marker must stay.",
            "",
            "### Rollback",
            "Keep rollback instructions between unmatched start marker and real downloads block.",
            "",
            *module._downloads_section("v1.2.0", repo="owner/project"),
            "",
            "## What's Changed",
            "* Release format example:",
            "",
            fenced_example,
            "",
            tilde_example,
        ]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-20T05:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    section = module._section_for(archived, "1.2.0")
    assert f"{module.DOWNLOADS_END_MARKER} Inline text next to marker must stay." in section
    assert "### Rollback\nKeep rollback instructions between unmatched start marker and real downloads block." in section
    assert fenced_example in section
    assert tilde_example in section


def test_archive_preserves_custom_mirror_mixed_links_and_pipeless_extended_rows(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    mirror_section = "\n".join(module._downloads_section("v1.2.0", repo="owner/project")[1:-1]).replace(
        "https://github.com/owner/project/releases/download/v1.2.0/SHA256SUMS.txt",
        "https://github.com/owner/emergency-mirror/releases/download/v1.2.0/SHA256SUMS.txt",
    )
    mixed_lines = module._downloads_section("v1.2.1", repo="owner/project")[1:-1]
    mixed_lines[-1] = mixed_lines[-1].replace(
        "[`SHA256SUMS.txt`](https://github.com/owner/project/releases/download/v1.2.1/SHA256SUMS.txt)",
        "`SHA256SUMS.txt`",
    )
    mixed_section = "\n".join(mixed_lines)
    pipeless_sixth_row_section = "\n".join(
        [
            *module._downloads_section("v1.2.2", repo="owner/project")[1:-1],
            "Windows | x64 | Emergency Backup | `backup.zip` | Back up `.env` first",
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T06:00:00Z",
            "body": f"## v1.2.0\n\n{mirror_section}\n\n## What's Changed\n* Mirror link (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T07:00:00Z",
            "body": f"## v1.2.1\n\n{mixed_section}\n\n## What's Changed\n* Mixed link (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-20T08:00:00Z",
            "body": f"## v1.2.2\n\n{pipeless_sixth_row_section}\n\n## What's Changed\n* Extended row (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    module.archive_release("v1.2.0")
    module.archive_release("v1.2.1")
    module.archive_release("v1.2.2")

    archived = changelog.read_text(encoding="utf-8")
    assert mirror_section in module._section_for(archived, "1.2.0")
    assert mixed_section in module._section_for(archived, "1.2.1")
    assert pipeless_sixth_row_section in module._section_for(archived, "1.2.2")


def test_archive_strips_top_matrix_while_preserving_list_and_blockquote_fenced_examples(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    generated_lines = module._downloads_section("v1.2.0", repo="owner/project")
    inline_list_fence = "\n".join(
        [
            "- ```markdown",
            *(f"  {line}" if line else "" for line in generated_lines),
            "  ```",
        ]
    )
    ordered_list_tilde_fence = "\n".join(
        [
            "10. Template snippet:",
            "    ~~~markdown",
            *(f"    {line}" if line else "" for line in generated_lines),
            "    ~~~",
        ]
    )
    blockquote_fence = "\n".join(
        [
            "> ```markdown",
            *(f"> {line}" if line else ">" for line in generated_lines),
            "> ```",
        ]
    )
    release_body = "\n".join(
        [
            "## v1.2.0",
            "",
            *generated_lines,
            "",
            "## What's Changed",
            "* Added release notes download matrix (#2876):",
            inline_list_fence,
            "",
            ordered_list_tilde_fence,
            "",
            blockquote_fence,
        ]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-20T09:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    section = module._section_for(archived, "1.2.0")
    expected_section = "\n".join(
        [
            "## What's Changed",
            "* Added release notes download matrix (#2876):",
            inline_list_fence,
            "",
            ordered_list_tilde_fence,
            "",
            blockquote_fence,
        ]
    )
    assert section == expected_section

    unclosed_list_fence_before_top_matrix = "\n".join(
        [
            "### Highlights",
            "- ```markdown",
            "  unclosed snippet inside list item",
            "",
            *generated_lines,
            "",
            "## What's Changed",
            "* Top-level matrix after unclosed list fence still stripped (#2876)",
        ]
    )
    assert module._strip_downloads_section(
        unclosed_list_fence_before_top_matrix,
        tag="v1.2.0",
        repo="owner/project",
    ) == (
        "### Highlights\n"
        "- ```markdown\n"
        "  unclosed snippet inside list item\n\n"
        "## What's Changed\n"
        "* Top-level matrix after unclosed list fence still stripped (#2876)"
    )


def test_archive_preserves_fences_after_non_interrupting_or_empty_list_and_nested_lazy_continuation(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    generated_lines = module._downloads_section("v1.2.0", repo="owner/project")
    non_interrupting_ordered = "\n".join(
        [
            "Steps:",
            "2. Copy the template",
            "   ```markdown",
            *generated_lines,
            "```",
        ]
    )
    empty_item_then_blank = "\n".join(
        [
            "-",
            "",
            "  ```markdown",
            *generated_lines,
            "```",
        ]
    )
    nested_lazy_continuation = "\n".join(
        [
            "- > Copy this",
            "into the release.",
            "",
            "    ```markdown",
            *(f"  {line}" if line else "" for line in generated_lines),
            "    ```",
        ]
    )
    inline_ordered_tilde = "\n".join(
        [
            "10. ~~~markdown",
            *(f"    {line}" if line else "" for line in generated_lines),
            "    ~~~",
        ]
    )
    preserved_tail = "\n\n".join(
        [
            "## What's Changed",
            non_interrupting_ordered,
            empty_item_then_blank,
            nested_lazy_continuation,
            inline_ordered_tilde,
        ]
    )
    release_body = "\n".join(["## v1.2.0", "", *generated_lines, "", preserved_tail])

    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-20T10:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == preserved_tail


def test_archive_preserves_list_fence_after_autolink_lazy_continuation_and_html_pre_blocks(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    generated_lines = module._downloads_section("v1.2.0", repo="owner/project")
    autolink_list_fence = "\n".join(
        [
            "- Copy the template at",
            "<https://example.com>",
            "",
            "    ```markdown",
            *(f"  {line}" if line else "" for line in generated_lines),
            "    ```",
        ]
    )
    inline_span_list_fence = "\n".join(
        [
            "- Contact <maintainers@example.com> or",
            "<span>copy the snippet below</span>:",
            "",
            "    ```markdown",
            *(f"  {line}" if line else "" for line in generated_lines),
            "    ```",
        ]
    )
    html_pre_block = "\n".join(
        [
            "<pre>",
            *generated_lines,
            "</pre>",
        ]
    )
    multiline_html_comment = "\n".join(
        [
            "<!--",
            *generated_lines[1:-1],
            "-->",
        ]
    )
    preserved_tail = "\n\n".join(
        [
            "## What's Changed",
            autolink_list_fence,
            inline_span_list_fence,
            html_pre_block,
            multiline_html_comment,
        ]
    )
    release_body = "\n".join(["## v1.2.0", "", *generated_lines, "", preserved_tail])

    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps(
            {
                "isDraft": False,
                "publishedAt": "2026-12-20T11:00:00Z",
                "body": release_body,
                "url": "https://github.com/owner/project/releases/tag/v1.2.0",
            }
        ),
    )

    module.archive_release("v1.2.0")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == preserved_tail


def test_archive_preserves_single_cell_pipeless_sixth_row_in_marked_and_unmarked_matrices(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    marked_lines = module._downloads_section("v1.2.0", repo="owner/project")
    marked_extended = "\n".join(
        [
            *marked_lines[:-1],
            "Windows ARM64 package will follow.",
            marked_lines[-1],
        ]
    )
    expected_marked_table = "\n".join(
        [
            *marked_lines[1:-1],
            "Windows ARM64 package will follow.",
        ]
    )

    unmarked_extended = "\n".join(
        [
            *module._downloads_section("v1.2.1", repo="owner/project")[1:-1],
            "Windows ARM64 package will follow.",
        ]
    )
    outer_open_table_wrapping_matrix = "\n".join(
        [
            "### Downloads",
            "",
            "| Stage | Details |",
            "| --- | --- |",
            "Pending mirror verification",
            *module._downloads_section("v1.2.2", repo="owner/project")[3:-1],
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T12:00:00Z",
            "body": f"## v1.2.0\n\n{marked_extended}\n\n## What's Changed\n* Marked 1-cell row (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T13:00:00Z",
            "body": f"## v1.2.1\n\n{unmarked_extended}\n\n## What's Changed\n* Unmarked 1-cell row (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-20T14:00:00Z",
            "body": f"## v1.2.2\n\n{outer_open_table_wrapping_matrix}\n\n## What's Changed\n* Outer table (#2876)",
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    module.archive_release("v1.2.0")
    module.archive_release("v1.2.1")
    module.archive_release("v1.2.2")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == (
        f"{expected_marked_table}\n\n## What's Changed\n* Marked 1-cell row (#2876)"
    )
    assert module._section_for(archived, "1.2.1") == (
        f"{unmarked_extended}\n\n## What's Changed\n* Unmarked 1-cell row (#2876)"
    )
    assert module._section_for(archived, "1.2.2") == (
        f"{outer_open_table_wrapping_matrix}\n\n## What's Changed\n* Outer table (#2876)"
    )


def test_archive_handles_setext_lazy_continuations_single_col_tables_ordered_lists_and_setext_boundaries(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def _indent_nonempty(lines: list[str], spaces: int) -> list[str]:
        prefix = " " * spaces
        return [f"{prefix}{line}" if line else "" for line in lines]

    marked_120 = module._downloads_section("v1.2.0", repo="owner/project")
    setext_lazy_list_fence = "\n".join(
        [
            "- Template",
            "===",
            "",
            "    ~~~markdown",
            *_indent_nonempty(marked_120, 2),
            "    ~~~",
        ]
    )
    setext_lazy_nested_bq_fence = "\n".join(
        [
            "- > Template",
            "===",
            "",
            "    ~~~markdown",
            *_indent_nonempty(marked_120, 2),
            "    ~~~",
        ]
    )
    table_then_ordered_2_fence = "\n".join(
        [
            "| Step | Details |",
            "| --- | --- |",
            "| 1 | Preview |",
            "2. ~~~markdown",
            *_indent_nonempty(marked_120, 3),
            "   ~~~",
        ]
    )
    expected_120 = "\n\n".join(
        [
            "## What's Changed",
            setext_lazy_list_fence,
            setext_lazy_nested_bq_fence,
            table_then_ordered_2_fence,
        ]
    )

    single_col_colon_table_121 = "\n".join(
        [
            "### Downloads",
            "",
            "| Stage |",
            ":---:",
            "| Pending |",
            *module._downloads_section("v1.2.1", repo="owner/project")[3:-1],
            "",
            "## What's Changed",
            "* Single-column outer table (#2876)",
        ]
    )

    unmarked_122 = "\n".join(module._downloads_section("v1.2.2", repo="owner/project")[1:-1])
    unmarked_then_ordered_2 = f"{unmarked_122}\n2. Upgrade\n\n## What's Changed\n* Ordered item after table (#2876)"

    unmarked_123 = "\n".join(module._downloads_section("v1.2.3", repo="owner/project")[1:-1])
    unmarked_then_indented_code = (
        f"{unmarked_123}\n    verify_checksum.sh\n\n## What's Changed\n* Indented code after table (#2876)"
    )

    rollback_table_124 = "\n".join(module._downloads_section("v1.2.4", repo="owner/project")[3:-1])
    setext_rollback_boundary_124 = (
        "### Downloads\n\n"
        "See Assets.\n\n"
        "Rollback\n"
        "--------\n\n"
        f"{rollback_table_124}"
    )

    standalone_multiline_comment_125 = "\n".join(
        [
            "<!--",
            *module._downloads_section("v1.2.5", repo="owner/project")[1:-1],
            "-->",
            "",
            "## What's Changed",
            "* Standalone multiline comment (#2876)",
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T15:00:00Z",
            "body": "\n".join(["## v1.2.0", "", *marked_120, "", expected_120]),
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T16:00:00Z",
            "body": f"## v1.2.1\n\n{single_col_colon_table_121}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-20T17:00:00Z",
            "body": f"## v1.2.2\n\n{unmarked_then_ordered_2}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-20T18:00:00Z",
            "body": f"## v1.2.3\n\n{unmarked_then_indented_code}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-20T19:00:00Z",
            "body": f"## v1.2.4\n\n{setext_rollback_boundary_124}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.4",
        },
        "v1.2.5": {
            "isDraft": False,
            "publishedAt": "2026-12-20T20:00:00Z",
            "body": f"## v1.2.5\n\n{standalone_multiline_comment_125}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.5",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2", "v1.2.3", "v1.2.4", "v1.2.5"):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == expected_120
    assert module._section_for(archived, "1.2.1") == single_col_colon_table_121
    assert module._section_for(archived, "1.2.2") == (
        "### Downloads\n\n2. Upgrade\n\n## What's Changed\n* Ordered item after table (#2876)"
    )
    assert module._section_for(archived, "1.2.3") == (
        "### Downloads\n\n    verify_checksum.sh\n\n## What's Changed\n* Indented code after table (#2876)"
    )
    assert module._section_for(archived, "1.2.4") == setext_rollback_boundary_124
    assert module._section_for(archived, "1.2.5") == standalone_multiline_comment_125


def test_archive_handles_sibling_list_items_marked_rollback_boundaries_and_leading_indented_body(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def _indent_nonempty(lines: list[str], spaces: int) -> list[str]:
        prefix = " " * spaces
        return [f"{prefix}{line}" if line else "" for line in lines]

    marked_120 = module._downloads_section("v1.2.0", repo="owner/project")
    empty_sibling_then_top_fence = "\n".join(
        [
            "- First",
            "-",
            "",
            "  ~~~markdown",
            *marked_120,
            "  ~~~",
        ]
    )
    ordered_sibling_reindented_fence = "\n".join(
        [
            "1.  First",
            "2. ~~~markdown",
            *_indent_nonempty(marked_120, 3),
            "   ~~~",
        ]
    )
    expected_120 = "\n\n".join(
        [
            "## What's Changed",
            empty_sibling_then_top_fence,
            ordered_sibling_reindented_fence,
        ]
    )

    table_121 = "\n".join(module._downloads_section("v1.2.1", repo="owner/project")[3:-1])
    marked_with_setext_rollback_121 = "\n".join(
        [
            "## v1.2.1",
            "",
            module.DOWNLOADS_START_MARKER,
            "### Downloads",
            "",
            table_121,
            "",
            "Rollback",
            "--------",
            "",
            table_121,
            module.DOWNLOADS_END_MARKER,
            "",
            "## Notes",
            "* Keep Setext Rollback inside markers (#2876)",
        ]
    )
    expected_121 = f"Rollback\n--------\n\n{table_121}\n\n## Notes\n* Keep Setext Rollback inside markers (#2876)"

    marked_122 = "\n".join(module._downloads_section("v1.2.2", repo="owner/project"))
    headerless_indented_body_122 = f"    - Example\n\n  ~~~markdown\n{marked_122}\n  ~~~"

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T21:00:00Z",
            "body": "\n".join(["## v1.2.0", "", *marked_120, "", expected_120]),
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T22:00:00Z",
            "body": marked_with_setext_rollback_121,
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:00:00Z",
            "body": headerless_indented_body_122,
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2"):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == expected_120
    assert f"\n\n    - Example\n\n  ~~~markdown\n{marked_122}\n  ~~~\n\n" in archived
    assert module._section_for(archived, "1.2.1") == expected_121


def test_archive_handles_bare_cr_leading_blank_lines_pipefree_summary_h4_rollback_and_link_defs(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def _indent_nonempty(lines: list[str], spaces: int) -> list[str]:
        prefix = " " * spaces
        return [f"{prefix}{line}" if line else "" for line in lines]

    marked_120 = "\n".join(module._downloads_section("v1.2.0", repo="owner/project"))
    bare_cr_body_120 = f"\r~~~markdown\n{marked_120}\n~~~"

    marked_121 = "\n".join(module._downloads_section("v1.2.1", repo="owner/project"))
    pipefree_summary_body_121 = f"Summary\n:---:\n2. Copy\n\n   ~~~markdown\n{marked_121}\n~~~"

    table_122 = "\n".join(module._downloads_section("v1.2.2", repo="owner/project")[3:-1])
    h4_marked_rollback_122 = (
        f"{module.DOWNLOADS_START_MARKER}\n"
        f"#### Rollback\n\n{table_122}\n"
        f"{module.DOWNLOADS_END_MARKER}\n\nNotes"
    )

    marked_123_lines = module._downloads_section("v1.2.3", repo="owner/project")
    link_ref_def_body_123 = "\n".join(
        [
            "[docs]: https://example.com",
            "2. ~~~markdown",
            *_indent_nonempty(marked_123_lines, 3),
            "   ~~~",
        ]
    )

    leading_blank_only_downloads_124 = " \n## v1.2.4\n\n" + "\n".join(
        module._downloads_section("v1.2.4", repo="owner/project")
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:10:00Z",
            "body": bare_cr_body_120,
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:20:00Z",
            "body": pipefree_summary_body_121,
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:30:00Z",
            "body": h4_marked_rollback_122,
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:40:00Z",
            "body": link_ref_def_body_123,
            "url": "https://github.com/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-20T23:50:00Z",
            "body": leading_blank_only_downloads_124,
            "url": "https://github.com/owner/project/releases/tag/v1.2.4",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2", "v1.2.3"):
        module.archive_release(rel_tag)
    with pytest.raises(ValueError, match="published release notes"):
        module.archive_release("v1.2.4")

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == f"~~~markdown\n{marked_120}\n~~~"
    assert module._section_for(archived, "1.2.1") == pipefree_summary_body_121
    assert module._section_for(archived, "1.2.2") == h4_marked_rollback_122
    assert module._section_for(archived, "1.2.3") == link_ref_def_body_123
    assert "## [1.2.4]" not in archived


def test_archive_preserves_fully_delinked_plain_filename_downloads_matrices(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "## [Unreleased]\n\n"
        "## [1.0.0] - 2026-10-01\n\nInitial.\n\n"
        "[Unreleased]: https://github.com/owner/project/compare/v1.0.0...HEAD\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    marked_delinked_lines_120 = module._downloads_section("v1.2.0", repo="")
    marked_delinked_body_120 = "\n".join(
        [
            "## v1.2.0",
            "",
            *marked_delinked_lines_120,
            "",
            "## What's Changed",
            "* Paused direct installer hyperlinks (#2876)",
        ]
    )
    expected_120 = "\n".join(
        [
            *marked_delinked_lines_120[1:-1],
            "",
            "## What's Changed",
            "* Paused direct installer hyperlinks (#2876)",
        ]
    )

    unmarked_delinked_section_121 = "\n".join(
        [
            *module._downloads_section("v1.2.1", repo="")[1:-1],
            "",
            "## What's Changed",
            "* Markerless delinked package inventory (#2876)",
        ]
    )

    marked_delinked_lines_122 = module._downloads_section("v1.2.2", repo="")
    expected_122 = "\n".join(
        [
            *marked_delinked_lines_122[1:-1],
            "",
            "## What's Changed",
            "* Delinked archive without release URL (#2876)",
        ]
    )

    non_github_url_lines_123 = module._downloads_section("v1.2.3", repo="owner/project")
    expected_123 = "\n".join(
        [
            *non_github_url_lines_123[1:-1],
            "",
            "## What's Changed",
            "* Enterprise URL mismatch fails closed (#2876)",
        ]
    )

    delinked_non_github_lines_124 = module._downloads_section("v1.2.4", repo="")
    expected_124 = "\n".join(
        [
            *delinked_non_github_lines_124[1:-1],
            "",
            "## What's Changed",
            "* Delinked enterprise release inventory (#2876)",
        ]
    )

    null_url_delinked_lines_125 = module._downloads_section("v1.2.5", repo="")
    expected_125 = "\n".join(
        [
            *null_url_delinked_lines_125[1:-1],
            "",
            "## What's Changed",
            "* Null release URL with Unreleased footer (#2876)",
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-21T01:00:00Z",
            "body": marked_delinked_body_120,
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-21T02:00:00Z",
            "body": f"## v1.2.1\n\n{unmarked_delinked_section_121}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-21T03:00:00Z",
            "body": "\n".join(
                [
                    "## v1.2.2",
                    "",
                    *marked_delinked_lines_122,
                    "",
                    "## What's Changed",
                    "* Delinked archive without release URL (#2876)",
                ]
            ),
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-21T04:00:00Z",
            "body": "\n".join(
                [
                    "## v1.2.3",
                    "",
                    *non_github_url_lines_123,
                    "",
                    "## What's Changed",
                    "* Enterprise URL mismatch fails closed (#2876)",
                ]
            ),
            "url": "https://ghe.example.internal/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-21T04:20:00Z",
            "body": "\n".join(
                [
                    "## v1.2.4",
                    "",
                    *delinked_non_github_lines_124,
                    "",
                    "## What's Changed",
                    "* Delinked enterprise release inventory (#2876)",
                ]
            ),
            "url": "https://ghe.example.internal/owner/project/releases/tag/v1.2.4",
        },
        "v1.2.5": {
            "isDraft": False,
            "publishedAt": "2026-12-21T04:40:00Z",
            "body": "\n".join(
                [
                    "## v1.2.5",
                    "",
                    *null_url_delinked_lines_125,
                    "",
                    "## What's Changed",
                    "* Null release URL with Unreleased footer (#2876)",
                ]
            ),
            "url": None,
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2", "v1.2.3", "v1.2.4", "v1.2.5"):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == expected_120
    assert module._section_for(archived, "1.2.1") == unmarked_delinked_section_121
    assert module._section_for(archived, "1.2.2") == expected_122
    assert module._section_for(archived, "1.2.3") == expected_123
    assert module._section_for(archived, "1.2.4") == expected_124
    assert module._section_for(archived, "1.2.5") == expected_125
    assert "[Unreleased]: https://ghe.example.internal/owner/project/compare/v1.2.4...HEAD" in archived
    assert "[1.2.2]:" not in archived
    assert "[1.2.5]:" not in archived


def test_archive_preserves_rollback_downloads_subsections_inside_and_outside_markers(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    unmodified_120_lines = module._downloads_section("v1.2.0", repo="owner/project")
    top_modified_120_inner = "\n".join(unmodified_120_lines[1:-1]).replace(
        "Recommended, auto-update supported",
        "Recommended; mirror available during peak hours",
    )
    rollback_reinstall_120 = "\n".join(
        [
            "## Rollback",
            "",
            "Restore `.env` and `stock_analysis.db` from backup, then reinstall from:",
            "",
            *unmodified_120_lines[1:-1],
        ]
    )
    enclosed_rollback_body_120 = "\n".join(
        [
            "## v1.2.0",
            "",
            module.DOWNLOADS_START_MARKER,
            top_modified_120_inner,
            "",
            rollback_reinstall_120,
            module.DOWNLOADS_END_MARKER,
            "",
            "## What's Changed",
            "* Enclosed rollback Downloads subsection (#2876)",
        ]
    )
    expected_120 = "\n\n".join(
        [
            top_modified_120_inner,
            rollback_reinstall_120,
            "## What's Changed\n* Enclosed rollback Downloads subsection (#2876)",
        ]
    )

    unmodified_121_lines = module._downloads_section("v1.2.1", repo="owner/project")
    rollback_reinstall_121 = "\n".join(
        [
            "## Rollback",
            "",
            "After restoring local configuration, reinstall using:",
            "",
            *unmodified_121_lines[1:-1],
        ]
    )
    enclosed_unmodified_top_body_121 = "\n".join(
        [
            "## v1.2.1",
            "",
            *unmodified_121_lines[:-1],
            "",
            rollback_reinstall_121,
            module.DOWNLOADS_END_MARKER,
            "",
            "## What's Changed",
            "* Strip only top matrix when end marker wraps Rollback (#2876)",
        ]
    )
    expected_121 = (
        f"{rollback_reinstall_121}\n\n"
        "## What's Changed\n* Strip only top matrix when end marker wraps Rollback (#2876)"
    )

    unmodified_122_inner = "\n".join(
        module._downloads_section("v1.2.2", repo="owner/project")[1:-1]
    )
    standalone_setext_rollback_122 = "\n".join(
        [
            "Rollback",
            "--------",
            "",
            "Reinstall packages after restoring `.env`:",
            "",
            unmodified_122_inner,
            "",
            "## What's Changed",
            "* Standalone leading Setext Rollback subsection (#2876)",
        ]
    )

    unmodified_123_lines = module._downloads_section("v1.2.3", repo="owner/project")
    top_modified_unmarked_123 = "\n".join(unmodified_123_lines[1:-1]).replace(
        "Extract and run",
        "Extract and run; keep previous portable folder as backup",
    )
    sibling_h3_rollback_marked_123 = "\n\n".join(
        [
            top_modified_unmarked_123,
            "### Rollback\n\nReinstall from the clean asset list if needed:",
            "\n".join(unmodified_123_lines),
            "## What's Changed\n* Second sibling Downloads section preserved (#2876)",
        ]
    )

    unmodified_124_lines = module._downloads_section("v1.2.4", repo="owner/project")
    h4_child_inside_markers_124 = "\n".join(
        [
            "## v1.2.4",
            "",
            *unmodified_124_lines[:-1],
            "",
            "#### Verification",
            "",
            "Run `shasum -a 256` before mounting the disk image.",
            module.DOWNLOADS_END_MARKER,
            "",
            "## What's Changed",
            "* Keep parent Downloads heading for H4 child note (#2876)",
        ]
    )
    expected_124 = (
        "### Downloads\n\n"
        "#### Verification\n\n"
        "Run `shasum -a 256` before mounting the disk image.\n\n"
        "## What's Changed\n"
        "* Keep parent Downloads heading for H4 child note (#2876)"
    )

    unmodified_125_lines = module._downloads_section("v1.2.5", repo="owner/project")
    top_modified_125_inner = "\n".join(unmodified_125_lines[1:-1]).replace(
        "Intel Macs",
        "Intel Macs (use regional mirror if throttled)",
    )
    prose_preamble_pair_body_125 = "\n".join(
        [
            "## v1.2.5",
            "",
            module.DOWNLOADS_START_MARKER,
            "Verify checksums before installing.",
            "",
            top_modified_125_inner,
            module.DOWNLOADS_END_MARKER,
            "",
            "### Rollback",
            "",
            "Reinstall from the clean asset list:",
            "",
            *unmodified_125_lines,
        ]
    )
    expected_125 = "\n\n".join(
        [
            "Verify checksums before installing.",
            top_modified_125_inner,
            "### Rollback",
            "Reinstall from the clean asset list:",
            "\n".join(unmodified_125_lines),
        ]
    )

    unmodified_126_lines = module._downloads_section("v1.2.6", repo="owner/project")
    top_modified_126_inner = "\n".join(unmodified_126_lines[1:-1]).replace(
        "Intel Macs",
        "Intel Macs (mirror paused)",
    )
    comment_preamble_pair_body_126 = "\n".join(
        [
            "## v1.2.6",
            "",
            module.DOWNLOADS_START_MARKER,
            "<!-- mirror paused -->",
            "",
            top_modified_126_inner,
            module.DOWNLOADS_END_MARKER,
            "",
            "### Rollback",
            "",
            "Reinstall from the clean asset list:",
            "",
            *unmodified_126_lines,
        ]
    )
    expected_126 = "\n\n".join(
        [
            "<!-- mirror paused -->",
            top_modified_126_inner,
            "### Rollback",
            "Reinstall from the clean asset list:",
            "\n".join(unmodified_126_lines),
        ]
    )

    unmodified_127_lines = module._downloads_section("v1.2.7", repo="owner/project")
    h4_outside_end_marker_127 = "\n".join(
        [
            "## v1.2.7",
            "",
            *unmodified_127_lines,
            "",
            "#### Verification",
            "Check the installer hash.",
            "",
            "## What's Changed",
            "* H4 child note after end marker keeps Downloads heading (#2876)",
        ]
    )
    expected_127 = (
        "### Downloads\n\n"
        "#### Verification\n"
        "Check the installer hash.\n\n"
        "## What's Changed\n"
        "* H4 child note after end marker keeps Downloads heading (#2876)"
    )

    unmodified_128_table = "\n".join(
        module._downloads_section("v1.2.8", repo="owner/project")[3:-1]
    )
    inner_markers_under_heading_128 = "\n".join(
        [
            "## v1.2.8",
            "",
            "### Downloads",
            module.DOWNLOADS_START_MARKER,
            unmodified_128_table,
            "",
            "Verify hash.",
            module.DOWNLOADS_END_MARKER,
            "",
            "## What's Changed",
            "* Inner marker pair removed atomically (#2876)",
        ]
    )
    expected_128 = (
        "### Downloads\n\n"
        "Verify hash.\n\n"
        "## What's Changed\n"
        "* Inner marker pair removed atomically (#2876)"
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-21T05:00:00Z",
            "body": enclosed_rollback_body_120,
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-21T06:00:00Z",
            "body": enclosed_unmodified_top_body_121,
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-21T07:00:00Z",
            "body": f"## v1.2.2\n\n{standalone_setext_rollback_122}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-21T08:00:00Z",
            "body": f"## v1.2.3\n\n{sibling_h3_rollback_marked_123}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-21T09:00:00Z",
            "body": h4_child_inside_markers_124,
            "url": "https://github.com/owner/project/releases/tag/v1.2.4",
        },
        "v1.2.5": {
            "isDraft": False,
            "publishedAt": "2026-12-21T09:15:00Z",
            "body": prose_preamble_pair_body_125,
            "url": "https://github.com/owner/project/releases/tag/v1.2.5",
        },
        "v1.2.6": {
            "isDraft": False,
            "publishedAt": "2026-12-21T09:30:00Z",
            "body": comment_preamble_pair_body_126,
            "url": "https://github.com/owner/project/releases/tag/v1.2.6",
        },
        "v1.2.7": {
            "isDraft": False,
            "publishedAt": "2026-12-21T09:45:00Z",
            "body": h4_outside_end_marker_127,
            "url": "https://github.com/owner/project/releases/tag/v1.2.7",
        },
        "v1.2.8": {
            "isDraft": False,
            "publishedAt": "2026-12-21T09:55:00Z",
            "body": inner_markers_under_heading_128,
            "url": "https://github.com/owner/project/releases/tag/v1.2.8",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in (
        "v1.2.0",
        "v1.2.1",
        "v1.2.2",
        "v1.2.3",
        "v1.2.4",
        "v1.2.5",
        "v1.2.6",
        "v1.2.7",
        "v1.2.8",
    ):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == expected_120
    assert module._section_for(archived, "1.2.1") == expected_121
    assert module._section_for(archived, "1.2.2") == standalone_setext_rollback_122
    assert module._section_for(archived, "1.2.3") == sibling_h3_rollback_marked_123
    assert module._section_for(archived, "1.2.4") == expected_124
    assert module._section_for(archived, "1.2.5") == expected_125
    assert module._section_for(archived, "1.2.6") == expected_126
    assert module._section_for(archived, "1.2.7") == expected_127
    assert module._section_for(archived, "1.2.8") == expected_128


def test_archive_preserves_subsequent_reinstall_table_after_edited_first_table_or_intro_prose(
    monkeypatch,
    tmp_path,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    def _mirror_header_table(tag: str) -> str:
        official_table = "\n".join(
            module._downloads_section(tag, repo="owner/project")[3:-1]
        )
        return official_table.replace(
            "| Platform | Architecture | Package | Download | Notes |",
            "| Platform | Architecture | Package | Mirror Download | Notes |",
            1,
        ).replace(
            "https://github.com/owner/project/releases/download/",
            "https://mirror.example.com/releases/download/",
        )

    official_table_120 = "\n".join(
        module._downloads_section("v1.2.0", repo="owner/project")[3:-1]
    )
    unmarked_mirror_then_reinstall_120 = "\n\n".join(
        [
            "### Downloads",
            _mirror_header_table("v1.2.0"),
            "After restoring `.env` and `stock_analysis.db` from backup, reinstall official assets:",
            official_table_120,
            "## What's Changed\n* Unmarked Mirror Download + official reinstall list (#2876)",
        ]
    )

    official_table_121 = "\n".join(
        module._downloads_section("v1.2.1", repo="owner/project")[3:-1]
    )
    marked_mirror_then_reinstall_inner_121 = "\n\n".join(
        [
            "### Downloads",
            _mirror_header_table("v1.2.1"),
            "Reinstall official packages if mirror checksums differ:",
            official_table_121,
        ]
    )
    marked_mirror_then_reinstall_body_121 = "\n".join(
        [
            "## v1.2.1",
            "",
            module.DOWNLOADS_START_MARKER,
            marked_mirror_then_reinstall_inner_121,
            module.DOWNLOADS_END_MARKER,
            "",
            "## What's Changed",
            "* Marked Mirror Download + official reinstall list (#2876)",
        ]
    )
    expected_121 = (
        f"{marked_mirror_then_reinstall_inner_121}\n\n"
        "## What's Changed\n* Marked Mirror Download + official reinstall list (#2876)"
    )

    official_table_122 = "\n".join(
        module._downloads_section("v1.2.2", repo="owner/project")[3:-1]
    )
    intro_prose_before_official_122 = "\n\n".join(
        [
            "### Downloads",
            "Back up `.env` first, then download one of the official packages below:",
            official_table_122,
            "## What's Changed\n* Introductory prose before official matrix (#2876)",
        ]
    )

    official_table_123 = "\n".join(
        module._downloads_section("v1.2.3", repo="owner/project")[3:-1]
    )
    pure_comment_before_unmodified_123 = "\n".join(
        [
            "## v1.2.3",
            "",
            "### Downloads",
            "<!-- internal release build note -->",
            "",
            official_table_123,
            "",
            "## What's Changed",
            "* Pure HTML comment before unmodified matrix still strips matrix (#2876)",
        ]
    )
    expected_123 = (
        "### Downloads\n"
        "<!-- internal release build note -->\n\n"
        "## What's Changed\n"
        "* Pure HTML comment before unmodified matrix still strips matrix (#2876)"
    )

    official_table_124 = "\n".join(
        module._downloads_section("v1.2.4", repo="owner/project")[3:-1]
    )
    comment_with_trailing_text_124 = "\n\n".join(
        [
            "### Downloads\n<!-- note --> Reinstall from the official packages below:",
            official_table_124,
            "## What's Changed\n* Visible text after inline comment fails closed (#2876)",
        ]
    )

    edited_table_125 = "\n".join(
        module._downloads_section("v1.2.5", repo="owner/project")[3:-1]
    ).replace(
        "Recommended, auto-update supported",
        "Recommended; back up local settings first",
    )
    official_unmarked_125 = "\n".join(
        module._downloads_section("v1.2.5", repo="owner/project")[1:-1]
    )
    headingless_pair_prose_then_rollback_125 = "\n".join(
        [
            "## v1.2.5",
            "",
            module.DOWNLOADS_START_MARKER,
            "Back up first.",
            "",
            edited_table_125,
            module.DOWNLOADS_END_MARKER,
            "",
            "### Rollback",
            "",
            "Reinstall:",
            "",
            official_unmarked_125,
        ]
    )
    expected_125 = "\n\n".join(
        [
            "Back up first.",
            edited_table_125,
            "### Rollback",
            "Reinstall:",
            official_unmarked_125,
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-21T10:00:00Z",
            "body": f"## v1.2.0\n\n{unmarked_mirror_then_reinstall_120}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-21T10:15:00Z",
            "body": marked_mirror_then_reinstall_body_121,
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-21T10:30:00Z",
            "body": f"## v1.2.2\n\n{intro_prose_before_official_122}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-21T10:45:00Z",
            "body": pure_comment_before_unmodified_123,
            "url": "https://github.com/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:00:00Z",
            "body": f"## v1.2.4\n\n{comment_with_trailing_text_124}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.4",
        },
        "v1.2.5": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:05:00Z",
            "body": headingless_pair_prose_then_rollback_125,
            "url": "https://github.com/owner/project/releases/tag/v1.2.5",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2", "v1.2.3", "v1.2.4", "v1.2.5"):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == unmarked_mirror_then_reinstall_120
    assert module._section_for(archived, "1.2.1") == expected_121
    assert module._section_for(archived, "1.2.2") == intro_prose_before_official_122
    assert module._section_for(archived, "1.2.3") == expected_123
    assert module._section_for(archived, "1.2.4") == comment_with_trailing_text_124
    assert module._section_for(archived, "1.2.5") == expected_125


def test_archive_respects_multiline_code_in_rollback_and_empty_generated_slot() -> None:
    module = _load_release_notes_module()
    tag, repo = "v1.2.0", "owner/project"
    generated = module._downloads_section(tag, repo=repo)
    manual = "\n".join(generated[1:-1])
    for ticks in ("`", "``"):
        body = (
            "### Rollback\n\n<details>\n<summary>Restore</summary>\n\n"
            f"Example {ticks}template\n</details> end{ticks}\n\n{manual}\n\n</details>"
        )
        assert module._strip_downloads_section(body, tag=tag, repo=repo) == body

    rollback = f"### Rollback\n\nUse these packages.\n\n{manual}"
    for filler in ("", "\n  \n", "<!-- template removed -->\n"):
        empty = f"{generated[0]}\n{filler}{generated[-1]}"
        assert module._strip_downloads_section(
            f"{empty}\n\n{rollback}", tag=tag, repo=repo
        ) == (f"{filler.strip()}\n\n{rollback}" if filler.strip() else rollback)

    # Unmatched ticks must not hide the real closing tag or the next generated slot.
    for end in ("", "``", "\n\n`"):
        prefix = f"<details>\n\nOpen `example\n</details>{end}"
        assert module._strip_downloads_section(
            f"{prefix}\n\n{manual}", tag=tag, repo=repo
        ) == prefix


def test_archive_preserves_downloads_inside_open_details_containers_across_blank_lines(
    monkeypatch,
    tmp_path,
) -> None:
    import time

    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)

    unmarked_120 = "\n".join(
        module._downloads_section("v1.2.0", repo="owner/project")[1:-1]
    )
    h3_rollback_details_120 = "\n".join(
        [
            "### Rollback",
            "",
            "<details>",
            "<summary>Post-restore reinstall packages</summary>",
            "",
            "Restore `.env` and `stock_analysis.db` first, then reinstall from:",
            "",
            unmarked_120,
            "",
            "</details>",
            "",
            "## What's Changed",
            "* Collapsible rollback Downloads table preserved (#2876)",
        ]
    )

    marked_121 = "\n".join(module._downloads_section("v1.2.1", repo="owner/project"))
    multiline_nested_details_121 = "\n".join(
        [
            "### Rollback",
            "",
            "<DETAILS",
            '  open data-title="a > b"',
            ">",
            "<summary>Outer collapsible rollback guide</summary>",
            "",
            "<details>",
            "<summary>Inner notes</summary>",
            "",
            "Backup verified.",
            "",
            "</details>",
            "",
            marked_121,
            "",
            "</DETAILS>",
        ]
    )

    marked_122 = "\n".join(module._downloads_section("v1.2.2", repo="owner/project"))
    decoy_details_tokens_before_real_matrix_122 = "\n".join(
        [
            "### Highlights",
            "- Added `<details>` collapsible sections and `` `<details open>` `` support",
            r"- Escape \`` here and \`` <details>` inline span",
            "<!-- <details> commented out tag must not open container -->",
            r"- Escaped \<details> literal and <details-badge>inline</details-badge>",
            '<div class="spacer"></div><br />',
            "",
            "```html",
            "<details>",
            "<summary>Unclosed inside code fence</summary>",
            "```",
            "",
            "<details>",
            "<summary>Closed details with inner H2</summary>",
            "",
            "## Scoped H2 Inside Details",
            "",
            "Inner text.",
            "</details>",
        ]
    )
    body_122 = "\n\n".join(
        [
            "## v1.2.2",
            decoy_details_tokens_before_real_matrix_122,
            marked_122,
            "## What's Changed\n* Real top-level matrix after closed/code details stripped (#2876)",
        ]
    )
    expected_122 = "\n\n".join(
        [
            decoy_details_tokens_before_real_matrix_122,
            "## What's Changed\n* Real top-level matrix after closed/code details stripped (#2876)",
        ]
    )

    unmarked_123 = "\n".join(
        module._downloads_section("v1.2.3", repo="owner/project")[1:-1]
    )
    multiline_comment_and_attrs_details_123 = "\n".join(
        [
            '<details title="post-restore',
            'packages">',
            "<summary>Backup</summary>",
            "<!--",
            "</details>",
            "-->",
            "",
            unmarked_123,
            "",
            "</details>",
        ]
    )

    unmarked_124 = "\n".join(
        module._downloads_section("v1.2.4", repo="owner/project")[1:-1]
    )
    split_equals_and_html_containers_124 = "\n\n".join(
        [
            "<details data-url=https://example.org/>\n\n" + unmarked_124 + "\n\n</details>",
            '<details\n title=\n "a>b">\n\n' + unmarked_124 + "\n\n</details>",
            '<div align="center">\n\n' + unmarked_124 + "\n\n</div>",
            "<section>\n\n" + unmarked_124 + "\n\n</section>",
            "<table><tr><td>\n\n" + unmarked_124 + "\n\n</td></tr></table>",
        ]
    )

    payloads = {
        "v1.2.0": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:15:00Z",
            "body": f"## v1.2.0\n\n{h3_rollback_details_120}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.0",
        },
        "v1.2.1": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:30:00Z",
            "body": f"## v1.2.1\n\n{multiline_nested_details_121}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.1",
        },
        "v1.2.2": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:45:00Z",
            "body": body_122,
            "url": "https://github.com/owner/project/releases/tag/v1.2.2",
        },
        "v1.2.3": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:50:00Z",
            "body": f"## v1.2.3\n\n{multiline_comment_and_attrs_details_123}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.3",
        },
        "v1.2.4": {
            "isDraft": False,
            "publishedAt": "2026-12-21T11:55:00Z",
            "body": f"## v1.2.4\n\n{split_equals_and_html_containers_124}",
            "url": "https://github.com/owner/project/releases/tag/v1.2.4",
        },
    }
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda command, **kw: json.dumps(payloads[command[3]]),
    )

    for rel_tag in ("v1.2.0", "v1.2.1", "v1.2.2", "v1.2.3", "v1.2.4"):
        module.archive_release(rel_tag)

    archived = changelog.read_text(encoding="utf-8")
    assert module._section_for(archived, "1.2.0") == h3_rollback_details_120
    assert module._section_for(archived, "1.2.1") == multiline_nested_details_121
    assert module._section_for(archived, "1.2.2") == expected_122
    assert module._section_for(archived, "1.2.3") == multiline_comment_and_attrs_details_123
    assert module._section_for(archived, "1.2.4") == split_equals_and_html_containers_124

    assert module._strip_downloads_section(
        f"Escape \\`` here.\n\n{unmarked_120}",
        tag="v1.2.0",
        repo="owner/project",
    ) == "Escape \\`` here."

    long_attr = "post-restore-reinstallation-" * 200
    redos_probe = (
        f"<details\n  id={long_attr}\n  open>\n\n{unmarked_120}\n\n</details>"
    )
    mismatched_probe = ("<div>" * 4000) + ("</section>" * 4000) + f"\n\n{unmarked_120}\n\n" + ("</div>" * 4000)
    t0 = time.perf_counter()
    assert (
        module._strip_downloads_section(
            redos_probe,
            tag="v1.2.0",
            repo="owner/project",
        )
        == redos_probe
    )
    assert (
        module._strip_downloads_section(
            mismatched_probe,
            tag="v1.2.0",
            repo="owner/project",
        )
        == mismatched_probe
    )
    assert (time.perf_counter() - t0) < 0.2
