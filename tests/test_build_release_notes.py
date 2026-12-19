from __future__ import annotations

import importlib.util
import io
import json
import logging
import urllib.error
from pathlib import Path

import pytest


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
    assert 'daily-stock-analysis-windows-installer-$env:RELEASE_TAG.exe' in workflow_text
    assert 'daily-stock-analysis-windows-noinstall-$env:RELEASE_TAG.zip' in workflow_text
    assert 'daily-stock-analysis-macos-${{ matrix.arch }}-${RELEASE_TAG}.dmg' in workflow_text
    assert "arch: arm64" in workflow_text and "arch: x64" in workflow_text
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


@pytest.mark.parametrize("raw_repo", [None, "", "   ", "../bad", "invalid-repo-name"])
def test_build_download_matrix_falls_back_to_plain_filenames_without_valid_repo(
    monkeypatch,
    tmp_path,
    raw_repo,
) -> None:
    module = _load_release_notes_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [Unreleased]\n", encoding="utf-8")
    monkeypatch.setattr(module, "CHANGELOG", changelog)
    monkeypatch.setattr(module, "_run_git", lambda *args: "v1.2.0\nv1.1.0")
    monkeypatch.setattr(module, "_contributors", lambda previous, tag: [])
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
        "### Downloads\n\n"
        "| Platform | Architecture | Package | Download | Notes |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| Windows | x64 | Installer (`.exe`) | `daily-stock-analysis-windows-installer-v1.2.0.exe` | Recommended |\n\n"
        "## What's Changed\n"
        "* Preserved level-2 heading (#2873)"
    )
    assert module._strip_downloads_section(markerless) == "## What's Changed\n* Preserved level-2 heading (#2873)"

    relocated_with_trailing_spaces = (
        "### Highlights\n"
        "- Hard break preserved  \n\n"
        f"{module.DOWNLOADS_START_MARKER}\n"
        "### Downloads\n\n"
        "| Platform | Architecture | Package | Download | Notes |\n"
        f"{module.DOWNLOADS_END_MARKER}"
    )
    assert module._strip_downloads_section(relocated_with_trailing_spaces) == (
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
