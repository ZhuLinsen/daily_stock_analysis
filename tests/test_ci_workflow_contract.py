# -*- coding: utf-8 -*-
"""Contracts for selective CI gates and their cross-layer inputs."""

from __future__ import annotations

import os
import shutil
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def _workflow(relative_path: str) -> dict:
    return yaml.load(_read(relative_path), Loader=yaml.BaseLoader)


def _change_filters(ci: dict) -> tuple[dict, dict]:
    changes_job = ci["jobs"]["changes"]
    filter_steps = [
        step
        for step in changes_job["steps"]
        if str(step.get("uses", "")).startswith("dorny/paths-filter@")
    ]
    assert len(filter_steps) == 1
    filter_step = filter_steps[0]
    assert filter_step.get("id") == "filter"
    return changes_job, filter_step


def _expand_brace_pattern(pattern: str) -> list[str]:
    """Expand the single brace group used by the CI path filters."""
    if "{" not in pattern:
        return [pattern]
    prefix, remainder = pattern.split("{", 1)
    choices, suffix = remainder.split("}", 1)
    return [f"{prefix}{choice}{suffix}" for choice in choices.split(",")]


def _matches_every_rule(path: str, rules: list[str]) -> bool:
    def matches(rule: str) -> bool:
        patterns = _expand_brace_pattern(rule.removeprefix("!"))
        expanded_patterns: list[str] = []
        for pattern in patterns:
            expanded_patterns.append(pattern)
            if pattern.startswith("**/"):
                expanded_patterns.append(pattern[3:])
            if "/**/" in pattern:
                # Match picomatch/dorny paths-filter semantics where /**/ spans zero dirs.
                expanded_patterns.append(pattern.replace("/**/", "/"))
        matched = any(fnmatchcase(path, pattern) for pattern in expanded_patterns)
        return not matched if rule.startswith("!") else matched

    return all(matches(rule) for rule in rules)


def _filter_output(changed_paths: list[str], rules: list[str]) -> bool:
    return any(_matches_every_rule(path, rules) for path in changed_paths)


def test_heavy_ci_jobs_are_path_filtered_and_backend_tests_are_sharded() -> None:
    ci = _workflow(".github/workflows/ci.yml")
    changes_job, filter_step = _change_filters(ci)
    filters = str(filter_step["with"]["filters"])
    parsed_filters = yaml.load(filters, Loader=yaml.BaseLoader)

    assert changes_job["outputs"]["backend"] == (
        "${{ steps.filter.outputs.backend_non_web == 'true' || "
        "steps.filter.outputs.backend_web_contract == 'true' || "
        "(github.event_name != 'pull_request' && github.event_name != 'push' && "
        "steps.filter.outputs.backend_contract_assets == 'true') }}"
    )
    assert changes_job["outputs"]["backend_docs"] == (
        "${{ steps.filter.outputs.backend_contract_assets }}"
    )
    assert changes_job["outputs"]["docker"] == "${{ steps.filter.outputs.docker }}"
    assert changes_job["outputs"]["frontend"] == (
        "${{ steps.filter.outputs.frontend_code }}"
    )
    assert changes_job["outputs"]["frontend_runtime"] == (
        "${{ steps.filter.outputs.frontend_runtime }}"
    )
    assert changes_job["outputs"]["desktop"] == (
        "${{ steps.filter.outputs.desktop_code }}"
    )
    assert changes_job["outputs"]["site"] == (
        "${{ steps.filter.outputs.site_code }}"
    )
    assert changes_job["outputs"]["futu_packaging"] == (
        "${{ steps.filter.outputs.futu_packaging }}"
    )
    assert changes_job["outputs"]["desktop_upgrade"] == (
        "${{ steps.filter.outputs.desktop_upgrade }}"
    )
    assert filter_step["with"]["predicate-quantifier"] == "every"
    assert "main_entrypoint" not in parsed_filters
    assert len(parsed_filters["site_code"]) == 1
    assert set(_expand_brace_pattern(parsed_filters["site_code"][0])) == {
        "apps/dsa-site/**",
        "docs/**",
        "strategies/README.md",
        ".github/workflows/ci.yml",
    }
    assert parsed_filters["backend_non_web"] == [
        "**",
        "!apps/dsa-web/**",
        "!apps/dsa-site/**",
        "!docs/**",
        "!tests/fixtures/**",
        "!**/*.md",
        "!LICENSE",
    ]
    assert parsed_filters["frontend_code"] == [
        "{apps/dsa-web/**,scripts/web_auth_smoke.sh}",
        "!**/*.md",
    ]
    assert parsed_filters["frontend_runtime"] == [
        "{apps/dsa-web/**,scripts/web_auth_smoke.sh}",
        "!**/*.md",
        "!apps/dsa-web/src/**/__tests__/**",
        "!apps/dsa-web/**/*.test.ts",
        "!apps/dsa-web/**/*.test.tsx",
        "!apps/dsa-web/tests/**",
    ]
    assert parsed_filters["desktop_code"] == [
        "apps/dsa-desktop/**",
        "!**/*.md",
    ]
    assert parsed_filters["futu_packaging"][1:] == [
        "!**/*.md",
        "!apps/dsa-desktop/tests/**",
        "!apps/dsa-desktop/**/*.test.*",
    ]
    assert parsed_filters["docker"] == [
        "{*.py,api/**,bot/**,data_provider/**,src/**,strategies/**,templates/**,apps/dsa-web/**,docker/**,requirements.txt,.dockerignore,.github/workflows/ci.yml}",
        "!**/*.md",
        "!apps/dsa-web/vite.config.test.ts",
        "!apps/dsa-web/tests/**",
        "!apps/dsa-web/e2e/**",
    ]
    assert "docker:" in filters
    assert "docker/**" in filters
    assert set(
        _expand_brace_pattern(parsed_filters["backend_web_contract"][0])
    ) == {
        "apps/dsa-web/public/**",
        "apps/dsa-web/src/components/settings/llmProviderTemplates.ts",
        "apps/dsa-web/src/locales/settingsHelp.ts",
    }
    assert parsed_filters["backend_web_contract"][1] == "!**/*.md"
    assert set(
        _expand_brace_pattern(parsed_filters["backend_contract_assets"][0])
    ) >= {
        "THIRD_PARTY_NOTICES.md",
        "docs/architecture/**",
        "docs/alerts.md",
        "docs/full-guide.md",
        "tests/fixtures/**",
    }

    backend_tests_job = ci["jobs"]["backend-tests"]
    docs_contract_job = ci["jobs"]["docs-contract-tests"]
    backend_gate_job = ci["jobs"]["backend-gate"]
    docker_job = ci["jobs"]["docker-build"]
    desktop_tests_job = ci["jobs"]["desktop-tests"]
    web_gate_job = ci["jobs"]["web-gate"]
    ci_gate_job = ci["jobs"]["ci-gate"]
    assert "push" in ci["on"]
    assert "pull_request" in ci["on"]
    assert "merge_group" in ci["on"]
    assert ci["permissions"]["contents"] == "read"
    assert ci["concurrency"] == {
        "group": "ci-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert backend_tests_job["needs"] == ["changes"]
    assert backend_tests_job["if"] == "needs.changes.outputs.backend == 'true'"
    assert backend_tests_job["strategy"]["fail-fast"] == "false"
    assert backend_tests_job["strategy"]["matrix"]["shard"] == ["1", "2", "3"]
    assert docs_contract_job["needs"] == ["changes"]
    assert docs_contract_job["if"] == (
        "needs.changes.outputs.backend != 'true' && "
        "needs.changes.outputs.backend_docs == 'true'"
    )
    docs_test_step = next(
        step
        for step in docs_contract_job["steps"]
        if step["name"] == "✅ Docs and fixture contract tests"
    )
    assert "grep -rlE --include='test_*.py'" in docs_test_step["run"]
    assert "tests/test_*.py" not in docs_test_step["run"]
    assert '"$grep_rc" -eq 1' in docs_test_step["run"]
    assert '"$grep_rc" -ne 0' in docs_test_step["run"]
    assert 'pytest -m "not network"' in docs_test_step["run"]
    assert backend_gate_job["needs"] == [
        "changes",
        "ai-governance",
        "backend-tests",
        "docs-contract-tests",
    ]
    assert backend_gate_job["if"] == "always()"
    assert docker_job["needs"] == ["changes"]
    assert docker_job["if"] == (
        "needs.changes.outputs.docker == 'true' || "
        "(github.event_name != 'pull_request' && github.event_name != 'push')"
    )
    assert desktop_tests_job["needs"] == ["changes"]
    assert desktop_tests_job["if"] == "needs.changes.outputs.desktop == 'true'"
    assert web_gate_job["needs"] == ["changes"]
    expected_runtime_if = (
        "needs.changes.outputs.frontend_runtime == 'true' || "
        "github.event_name != 'pull_request'"
    )
    for unconditional_run in ("npm run lint", "npm test"):
        step = next(s for s in web_gate_job["steps"] if s.get("run") == unconditional_run)
        assert "if" not in step
    build_step = next(s for s in web_gate_job["steps"] if s.get("run") == "npm run build")
    assert build_step["if"] == expected_runtime_if
    smoke_step = next(s for s in web_gate_job["steps"] if s.get("run") == "npm run test:smoke")
    assert smoke_step["if"] == expected_runtime_if
    auth_step = next(s for s in web_gate_job["steps"] if s.get("run") == "bash scripts/web_auth_smoke.sh")
    assert auth_step["if"] == expected_runtime_if
    assert auth_step["working-directory"] == "."
    fixture_step = next(
        s
        for s in web_gate_job["steps"]
        if s.get("run") == "npx playwright test --config playwright.fixture.config.ts"
    )
    assert fixture_step["if"] == expected_runtime_if
    assert any(
        step.get("uses", "").startswith("actions/cache@")
        and "~/.cache/ms-playwright" in str(step.get("with", {}).get("path", ""))
        for step in web_gate_job["steps"]
    )
    site_gate_job = ci["jobs"]["site-gate"]
    assert site_gate_job["needs"] == ["changes"]
    assert site_gate_job["if"] == "needs.changes.outputs.site == 'true'"
    assert ci_gate_job["if"] == "always()"
    assert set(ci_gate_job["needs"]) == {
        "changes",
        "ai-governance",
        "backend-gate",
        "web-gate",
        "desktop-tests",
        "site-gate",
        "docker-build",
        "desktop-futu-package-windows",
        "desktop-futu-package-macos",
    }

    setup_action = _workflow(".github/actions/setup-backend/action.yml")
    assert setup_action["runs"]["using"] == "composite"
    action_install_step = next(
        step
        for step in setup_action["runs"]["steps"]
        if step.get("name") == "📦 Install dependencies"
    )
    assert action_install_step["shell"] == "bash"
    assert "uv pip install --system -r .github/requirements-ci.txt" in action_install_step["run"]
    assert "for attempt in 1 2 3" in action_install_step["run"]
    for job in (backend_tests_job, docs_contract_job):
        assert any(
            step.get("uses") == "./.github/actions/setup-backend"
            for step in job["steps"]
        )
    shard_step = next(
        step
        for step in backend_tests_job["steps"]
        if step["name"] == "✅ Offline test suite shard ${{ matrix.shard }}/3"
    )
    assert shard_step["env"] == {
        "PYTEST_SPLITS": "3",
        "PYTEST_GROUP": "${{ matrix.shard }}",
        "PYTEST_FIRST_SHARD_OVERHEAD": "25",
    }

    requirements = _read(".github/requirements-ci.txt")
    ci_gate = _read("scripts/ci_gate.sh")
    assert "pytest-xdist" not in requirements
    assert "PYTEST_WORKERS" not in ci_gate
    assert "pytest-split" not in requirements
    assert 'python scripts/ci_test_shard.py' in ci_gate
    assert '--first-shard-overhead "${PYTEST_FIRST_SHARD_OVERHEAD:-0}"' in ci_gate
    assert '.github/ci-test-durations.json' in ci_gate
    assert '--durations=30' in ci_gate


def test_ci_gate_reports_each_failed_job_and_still_accepts_skipped_optional_jobs() -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise the CI gate")

    step = _workflow(".github/workflows/ci.yml")["jobs"]["ci-gate"]["steps"][0]
    env = os.environ | dict.fromkeys(step["env"], "success")
    env["DESKTOP_MAC_RESULT"] = "skipped"
    success = subprocess.run([bash, "-e", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert success.returncode == 0, success.stdout + success.stderr

    env.update(BACKEND_GATE_RESULT="failure", WEB_GATE_RESULT="cancelled")
    failure = subprocess.run([bash, "-e", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert failure.returncode == 1
    assert "backend-gate=failure" in failure.stdout
    assert "web-gate=cancelled" in failure.stdout
    assert "desktop-futu-package-macos=skipped" not in failure.stdout


def test_docs_contract_tests_step_skips_cleanly_when_no_files_match(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise docs-contract-tests guard")

    docs_job = _workflow(".github/workflows/ci.yml")["jobs"]["docs-contract-tests"]
    step = next(
        s for s in docs_job["steps"] if s.get("name") == "✅ Docs and fixture contract tests"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_unrelated.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    # Put a failing python stub on PATH to prove pytest is never invoked on zero matches.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python"
    fake_py.write_text("#!/usr/bin/env bash\necho 'UNEXPECTED_PYTEST_CALL' >&2\nexit 99\n", encoding="utf-8")
    fake_py.chmod(0o755)
    env = os.environ | {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

    res = subprocess.run(
        [bash, "-euo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "No docs/fixture contract test files matched" in res.stdout
    assert "UNEXPECTED_PYTEST_CALL" not in res.stderr

    # A real grep error (exit code 2, e.g. missing tests directory) must fail the gate.
    empty_dir = tmp_path / "missing_tests"
    empty_dir.mkdir()
    err_res = subprocess.run(
        [bash, "-euo", "pipefail", "-c", step["run"]],
        cwd=empty_dir,
        env=env,
        capture_output=True,
        text=True,
    )
    assert err_res.returncode >= 2
    assert "Failed to discover docs/fixture contract tests" in err_res.stderr
    assert "UNEXPECTED_PYTEST_CALL" not in err_res.stderr


def test_docs_contract_tests_step_discovers_nested_fixture_tests(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise docs-contract-tests discovery")

    docs_job = _workflow(".github/workflows/ci.yml")["jobs"]["docs-contract-tests"]
    step = next(
        s for s in docs_job["steps"] if s.get("name") == "✅ Docs and fixture contract tests"
    )
    (tmp_path / "tests" / "agent").mkdir(parents=True)
    (tmp_path / "tests" / "test_top.py").write_text("DOCS_REF = 'docs/guide.md'\n", encoding="utf-8")
    (tmp_path / "tests" / "agent" / "test_fixture_consumer.py").write_text(
        "FIXTURE = 'fixtures/agent_data_quality.json'\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "agent" / "helper.py").write_text(
        "FIXTURE = 'fixtures/ignored.json'\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "agent" / "test_unrelated.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python"
    fake_py.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
    fake_py.chmod(0o755)
    env = os.environ | {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}

    res = subprocess.run(
        [bash, "-euo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Running 2 docs/fixture contract test files" in res.stdout
    assert "tests/agent/test_fixture_consumer.py" in res.stdout
    assert "tests/test_top.py" in res.stdout
    assert "tests/agent/helper.py" not in res.stdout
    assert "tests/agent/test_unrelated.py" not in res.stdout


def test_backend_filter_covers_mixed_changes_and_shared_web_assets() -> None:
    """Model heavy-job outputs for docs-only, code, and mixed changes."""
    ci = _workflow(".github/workflows/ci.yml")
    changes_job, filter_step = _change_filters(ci)
    filters = yaml.load(
        str(filter_step["with"]["filters"]),
        Loader=yaml.BaseLoader,
    )
    backend_filters = filters["backend_non_web"]
    frontend_filters = filters["frontend_code"]
    frontend_runtime_filters = filters["frontend_runtime"]
    site_filters = filters["site_code"]

    def outputs(changed_paths: list[str]) -> tuple[bool, bool, bool, bool, bool, bool]:
        backend_pr = (
            _filter_output(changed_paths, backend_filters)
            or _filter_output(changed_paths, filters["backend_web_contract"])
        )
        return (
            backend_pr,
            _filter_output(changed_paths, filters["backend_contract_assets"]),
            _filter_output(changed_paths, filters["docker"]),
            _filter_output(changed_paths, frontend_filters),
            _filter_output(changed_paths, frontend_runtime_filters),
            _filter_output(changed_paths, filters["futu_packaging"]),
        )

    assert filter_step["with"]["predicate-quantifier"] == "every"
    assert outputs(["docs/CHANGELOG.md"]) == (False, True, False, False, False, False)
    assert outputs(["docs/architecture/api_spec.json"])[0] is False
    assert outputs(["docs/architecture/api_spec.json"])[1] is True
    assert outputs(["docs/alerts.md"])[1] is True
    assert outputs(["tests/fixtures/notification_reports/aggregate_report.md"])[1] is True
    assert outputs(["tests/fixtures/agent_trajectory/sample.json"]) == (
        False,
        True,
        False,
        False,
        False,
        False,
    )
    assert outputs(["THIRD_PARTY_NOTICES.md"])[1] is True
    assert outputs(["docs/CONTRIBUTING.md"]) == (False, False, False, False, False, False)
    assert outputs(["README.md"]) == (False, False, False, False, False, False)
    assert outputs(["LICENSE"]) == (False, False, False, False, False, False)
    assert outputs(["apps/dsa-web/README.md"]) == (False, False, False, False, False, False)
    assert outputs(["apps/dsa-desktop/README.md"]) == (False, False, False, False, False, False)
    assert outputs(["src/config.py"]) == (True, False, True, False, False, False)
    assert outputs(["src/services/screening/pipeline.py"]) == (True, False, True, False, False, False)
    assert outputs(["bot/dispatcher.py"]) == (True, False, True, False, False, False)
    assert outputs(["data_provider/base.py"]) == (True, False, True, False, False, False)
    assert outputs(["strategies/bull_trend.yaml"]) == (True, False, True, False, False, False)
    assert outputs(["templates/report_markdown.j2"]) == (True, False, True, False, False, False)
    assert outputs(["templates/email_report.html.j2"]) == (True, False, True, False, False, False)
    assert outputs(["api/app.py"]) == (True, False, True, False, False, False)
    assert outputs(["server.py"]) == (True, False, True, False, False, False)
    assert outputs(["main.py"]) == (True, False, True, False, False, True)
    assert _filter_output(["main.py"], filters["desktop_upgrade"]) is True
    assert _filter_output(["main.py"], filters["futu_packaging"]) is True
    assert _filter_output(["apps/dsa-desktop/main.js"], filters["desktop_upgrade"]) is True
    assert _filter_output(["apps/dsa-desktop/main.js"], filters["futu_packaging"]) is True
    assert _filter_output(["apps/dsa-desktop/tests/main.test.js"], filters["futu_packaging"]) is False
    assert _filter_output(["apps/dsa-desktop/preload.test.js"], filters["futu_packaging"]) is False
    assert _filter_output(["apps/dsa-desktop/tests/main.test.js"], filters["desktop_code"]) is True
    assert _filter_output(["src/brokers/futu/client.py"], filters["futu_packaging"]) is True
    assert outputs(["requirements.txt"]) == (True, False, True, False, False, True)
    assert outputs(["docker/Dockerfile"]) == (True, False, True, False, False, False)
    assert outputs([".dockerignore"]) == (True, False, True, False, False, False)
    assert outputs(["scripts/web_auth_smoke.sh"]) == (True, False, False, True, True, False)

    docker_step_names = [step.get("name") for step in ci["jobs"]["docker-build"]["steps"]]
    assert "🐳 Docker smoke" not in docker_step_names
    docker_smoke_step = next(
        step for step in ci["jobs"]["docker-build"]["steps"] if step.get("name") == "🔍 Docker smoke imports"
    )
    assert "importlib.util.find_spec(pkg) is None" in docker_smoke_step["run"]
    assert "('litellm', 'orjson', 'openai')" in docker_smoke_step["run"]
    assert outputs(["apps/dsa-web/src/App.tsx"]) == (False, False, True, True, True, False)
    assert outputs(["apps/dsa-web/package-lock.json"]) == (False, False, True, True, True, False)
    assert outputs(["apps/dsa-web/src/pages/__tests__/PortfolioPage.test.tsx"]) == (
        False,
        False,
        True,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/src/components/layout/__tests__/DesktopUpdateIndicator.test.tsx"]) == (
        False,
        False,
        True,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/src/App.test.tsx"]) == (
        False,
        False,
        True,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/src/locales/settingsHelp.test.ts"]) == (
        False,
        False,
        True,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/vite.config.ts"]) == (
        False,
        False,
        True,
        True,
        True,
        False,
    )
    assert outputs(["apps/dsa-web/vite.config.test.ts"]) == (
        False,
        False,
        False,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/tests/ui_governance.test.ts"]) == (
        False,
        False,
        False,
        True,
        False,
        False,
    )
    assert outputs(["apps/dsa-web/e2e/fixtures/x6ai-settings.spec.ts"]) == (
        False,
        False,
        False,
        True,
        True,
        False,
    )
    assert outputs(["apps/dsa-web/src/App.tsx", "docs/CHANGELOG.md"]) == (
        False,
        True,
        True,
        True,
        True,
        False,
    )
    assert outputs(["apps/dsa-web/src/App.tsx", "src/config.py"]) == (
        True,
        False,
        True,
        True,
        True,
        False,
    )
    assert outputs(["apps/dsa-web/public/stocks.index.json"])[0] is True
    assert outputs(["apps/dsa-web/public/runtime/new-asset.json"])[0] is True
    assert _filter_output(["apps/dsa-site/src/pages/index.astro"], site_filters)
    assert _filter_output(["docs/data-center-diagnostics.md"], site_filters)
    assert _filter_output(["docs/architecture/api_spec.json"], site_filters)
    assert _filter_output(["docs/CHANGELOG.md"], site_filters)
    assert _filter_output(["strategies/README.md"], site_filters)
    assert _filter_output([".github/workflows/ci.yml"], site_filters)
    assert not _filter_output(["src/config.py"], site_filters)
    assert not _filter_output(["apps/dsa-web/src/App.tsx"], site_filters)


def test_browser_fixture_and_default_smoke_entrypoints_stay_separate() -> None:
    smoke = _read("apps/dsa-web/playwright.config.ts")
    fixture = _read("apps/dsa-web/playwright.fixture.config.ts")
    auth_smoke = _read("scripts/web_auth_smoke.sh")
    assert "testIgnore: '**/fixtures/**'" in smoke
    assert "outputDir: './test-results/smoke'" in smoke
    assert "testDir: './e2e/fixtures'" in fixture
    assert "outputDir: './test-results/fixtures'" in fixture
    assert "webServer:" in fixture
    assert "--output=test-results/auth-smoke" in auth_smoke
    steps = _workflow(".github/workflows/ci.yml")["jobs"]["web-gate"]["steps"]
    default = next(step for step in steps if step.get("run") == "npm run test:smoke")
    assert default["env"]["DSA_WEB_SMOKE_PASSWORD"] == ""
    assert any(step.get("run") == "npx playwright test --config playwright.fixture.config.ts" for step in steps)


def test_release_artifact_preflight_rejects_missing_platform_before_publication() -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required for release preflight")
    step = _workflow(".github/workflows/release.yml")["jobs"]["docker-merge-manifest"]["steps"][0]
    env = dict(os.environ, GITHUB_REPOSITORY="owner/repo", GITHUB_RUN_ID="123", RELEASE_TAG="v3.36.0")
    available = [
        "release-notes-v3.36.0", "desktop-windows-v3.36.0",
        "desktop-macos-arm64-v3.36.0", "desktop-macos-x64-v3.36.0",
    ]
    env["ARTIFACT_NAMES"] = "\n".join(available)
    run = 'gh() { printf "%s\\n" "$ARTIFACT_NAMES"; }\n' + step["run"]
    assert subprocess.run([bash, "-c", run], env=env, capture_output=True).returncode == 0

    env["ARTIFACT_NAMES"] = "\n".join(available[:-1])
    result = subprocess.run([bash, "-c", run], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "Missing or expired release artifact: desktop-macos-x64-v3.36.0" in result.stdout


def test_release_workflow_unifies_atomic_publish_and_native_arm64() -> None:
    for legacy in (
        ".github/workflows/create-release.yml",
        ".github/workflows/docker-publish.yml",
        ".github/workflows/desktop-release.yml",
    ):
        assert not (REPO_ROOT / legacy).exists()

    release = _workflow(".github/workflows/release.yml")
    jobs = release["jobs"]
    docker_matrix = jobs["docker-build"]["strategy"]["matrix"]["include"]
    assert {"platform": "linux/amd64", "arch": "amd64", "runner": "ubuntu-24.04"} in docker_matrix
    assert {"platform": "linux/arm64", "arch": "arm64", "runner": "ubuntu-24.04-arm"} in docker_matrix
    assert set(jobs["pre-release-gate"]["needs"]) == {"validate-release"}
    assert jobs["pre-release-gate"]["strategy"]["fail-fast"] == "false"
    assert jobs["pre-release-gate"]["strategy"]["matrix"]["shard"] == ["1", "2", "3"]
    # Manual workflow_dispatch re-releases check out historical tags that predate local composite actions.
    assert not any(
        step.get("uses") == "./.github/actions/setup-backend"
        for step in jobs["pre-release-gate"]["steps"]
    )
    release_install_step = next(
        step
        for step in jobs["pre-release-gate"]["steps"]
        if step.get("name") == "Install backend gate dependencies"
    )
    assert "uv pip install --system -r .github/requirements-ci.txt" in release_install_step["run"]
    assert "for attempt in 1 2 3" in release_install_step["run"]
    release_shard_step = next(
        step
        for step in jobs["pre-release-gate"]["steps"]
        if step.get("name") == "Run backend gate shard ${{ matrix.shard }}/3 before publish"
    )
    assert release_shard_step["env"]["PYTEST_FIRST_SHARD_OVERHEAD"] == "23"
    assert set(jobs["docker-build"]["needs"]) == {
        "validate-release",
        "pre-release-gate",
        "release-notes",
    }
    assert set(jobs["desktop-windows"]["needs"]) == {"validate-release"}
    assert set(jobs["desktop-macos"]["needs"]) == {"validate-release"}
    assert set(jobs["docker-merge-manifest"]["needs"]) == {
        "validate-release",
        "pre-release-gate",
        "release-notes",
        "docker-build",
        "desktop-windows",
        "desktop-macos",
    }
    assert set(jobs["publish-release"]["needs"]) == {
        "validate-release",
        "pre-release-gate",
        "release-notes",
        "docker-merge-manifest",
        "desktop-windows",
        "desktop-macos",
    }
    assert "permissions" not in jobs["validate-release"]
    assert "permissions" not in jobs["pre-release-gate"]
    assert jobs["release-notes"]["needs"] == ["validate-release"]
    assert jobs["release-notes"]["permissions"]["contents"] == "write"
    pre_outputs = jobs["validate-release"]["outputs"]
    assert pre_outputs["release_sha"] == "${{ steps.release_ref.outputs.release_sha }}"
    for job_name in ("pre-release-gate", "docker-build", "desktop-windows", "desktop-macos", "publish-release"):
        checkout = next(step for step in jobs[job_name]["steps"] if step.get("uses") == "actions/checkout@v5")
        assert checkout["with"]["ref"] == "${{ needs.validate-release.outputs.release_sha }}"
    validate = next(step for step in jobs["validate-release"]["steps"] if step.get("id") == "release_ref")
    assert 'git rev-parse --verify "refs/tags/${RELEASE_TAG}^{commit}"' in validate["run"]
    preflight = jobs["docker-merge-manifest"]
    assert preflight["permissions"]["actions"] == "read"
    assert preflight["steps"][0]["name"] == "Verify release artifacts before registry publication"
    preflight_command = preflight["steps"][0]["run"]
    assert "select(.expired == false and .size_in_bytes > 0)" in preflight_command
    for artifact in ("release-notes", "desktop-windows", "desktop-macos-arm64", "desktop-macos-x64"):
        assert artifact in preflight_command
    assert "ghcr_repo" not in pre_outputs
    assert "dockerhub_repo" not in pre_outputs
    for job_name in ("docker-build", "docker-merge-manifest"):
        resolve_ghcr = next(
            step
            for step in jobs[job_name]["steps"]
            if step.get("name") == "Resolve GHCR repository"
        )
        assert "tr '[:upper:]' '[:lower:]'" in str(resolve_ghcr.get("run", ""))
        assert 'echo "GHCR_REPO=${GHCR_REPO}" >> "$GITHUB_ENV"' in str(resolve_ghcr.get("run", ""))
        resolve_dockerhub = next(
            step
            for step in jobs[job_name]["steps"]
            if step.get("name") == "Resolve Docker Hub repository"
        )
        assert "tr '[:upper:]' '[:lower:]'" in str(resolve_dockerhub.get("run", ""))
    build_text = yaml.dump(jobs["docker-build"], sort_keys=False, width=4096)
    merge_text = yaml.dump(jobs["docker-merge-manifest"], sort_keys=False, width=4096)
    assert "needs.validate-release.outputs.ghcr_repo" not in build_text
    assert "needs.validate-release.outputs.ghcr_repo" not in merge_text
    assert "needs.validate-release.outputs.dockerhub_repo" not in build_text
    assert "needs.validate-release.outputs.dockerhub_repo" not in merge_text
    assert "needs.pre-release-gate.outputs." not in build_text
    assert "needs.pre-release-gate.outputs." not in merge_text
    assert "${{ env.GHCR_REPO }}" in build_text
    assert "${{ env.GHCR_REPO }}" in merge_text
    assert "${{ env.GHCR_REGISTRY }}/${{ env.GHCR_IMAGE_NAME }}" not in build_text
    assert "${{ env.GHCR_REGISTRY }}/${{ env.GHCR_IMAGE_NAME }}" not in merge_text

    merge_steps = jobs["docker-merge-manifest"]["steps"]
    step_names = [step.get("name", "") or step.get("uses", "") for step in merge_steps]
    idx_prev = step_names.index("Record previous latest digests")
    idx_stage = step_names.index("Stage immutable GHCR multi-arch manifest")
    idx_attest = next(
        i for i, step in enumerate(merge_steps)
        if str(step.get("uses", "")).startswith("actions/attest-build-provenance@")
    )
    idx_public_ghcr = step_names.index("Publish public GHCR tags")
    idx_dockerhub = step_names.index("Publish Docker Hub tags")
    assert idx_prev < idx_stage < idx_attest < idx_public_ghcr < idx_dockerhub
    stage_run = merge_steps[idx_stage]["run"]
    assert ":latest" not in stage_run
    assert "release_tag" not in stage_run
