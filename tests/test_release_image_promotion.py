"""Exercise version promotion, semver guarding, and recovery against an isolated registry model."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "promote_release_images.sh"
GHCR = "ghcr.io/example/dsa"
HUB = "docker.io/example/dsa"
NEW_GHCR = "sha256:" + "1" * 64
NEW_HUB = "sha256:" + "2" * 64
OLD_GHCR = "sha256:" + "3" * 64
OLD_HUB = "sha256:" + "4" * 64
HIGHER_GHCR = "sha256:" + "5" * 64
HIGHER_HUB = "sha256:" + "6" * 64
TAG = "v1.2.3"

FAKE_DOCKER = """#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys

state_file = Path(os.environ["REGISTRY_STATE"])
state = json.loads(state_file.read_text(encoding="utf-8"))
refs = state["refs"]
kinds = state.setdefault("kinds", {})
inspect_counts = state.setdefault("inspect_counts", {})
inspect_failures = state.get("inspect_failures", {})

command, *args = sys.argv[3:]
if command == "inspect":
    ref = args[0]
    count = inspect_counts.get(ref, 0) + 1
    inspect_counts[ref] = count
    state_file.write_text(json.dumps(state), encoding="utf-8")

    fail_spec = inspect_failures.get(ref)
    if fail_spec is not None:
        if isinstance(fail_spec, dict):
            when_count = fail_spec.get("on_call")
            if when_count is None or when_count == count:
                sys.exit(fail_spec["error"])
        else:
            sys.exit(str(fail_spec))

    if ref not in refs:
        sys.exit(state.get("not_found_error", "manifest unknown"))
    print(json.dumps(refs[ref]))
elif command == "create":
    prefer_index = True
    target = None
    sources = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--prefer-index=false":
            prefer_index = False
            i += 1
        elif arg == "--prefer-index=true":
            prefer_index = True
            i += 1
        elif arg in ("-t", "--tag"):
            target = args[i + 1]
            i += 2
        else:
            sources.append(arg)
            i += 1
    assert target and len(sources) == 1, f"unexpected create args: {args}"
    source = sources[0]
    digest = refs[source]
    kind = kinds.get(source, "index")
    if kind == "manifest" and prefer_index:
        wrapped = "sha256:" + hashlib.sha256(f"wrapped-index:{digest}".encode()).hexdigest()
        refs[target] = wrapped
        kinds[f"{target.rsplit(':', 1)[0]}@{wrapped}"] = "index"
    else:
        refs[target] = digest
    state_file.write_text(json.dumps(state), encoding="utf-8")
    fail_digest = os.environ.get("FAIL_DIGEST") or os.environ.get("RELEASE_DOCKERHUB_DIGEST")
    if target == os.environ.get("FAIL_TARGET") and digest == fail_digest:
        sys.exit("simulated failure after registry write")
else:
    sys.exit(f"unexpected command: {command}")
"""


def _write_fake_docker(tmp_path: Path) -> Path:
    impl = tmp_path / "fake_docker.py"
    impl.write_text(FAKE_DOCKER, encoding="utf-8")
    docker = tmp_path / "docker"
    py = Path(sys.executable).as_posix()
    docker.write_text(f'#!/usr/bin/env bash\nexec "{py}" "{impl.as_posix()}" "$@"\n', encoding="utf-8")
    docker.chmod(0o755)
    return docker


def _base_state() -> dict:
    return {
        "refs": {
            f"{GHCR}@{NEW_GHCR}": NEW_GHCR,
            f"{HUB}@{NEW_HUB}": NEW_HUB,
            f"{GHCR}@{OLD_GHCR}": OLD_GHCR,
            f"{HUB}@{OLD_HUB}": OLD_HUB,
            f"{GHCR}:latest": OLD_GHCR,
            f"{HUB}:latest": OLD_HUB,
        },
        "kinds": {
            f"{GHCR}@{NEW_GHCR}": "index",
            f"{HUB}@{NEW_HUB}": "index",
            f"{GHCR}@{OLD_GHCR}": "index",
            f"{HUB}@{OLD_HUB}": "index",
        },
    }


def _run_script(
    tmp_path: Path,
    state: dict,
    *,
    args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict, str]:
    _write_fake_docker(tmp_path)
    state_file = tmp_path / "registry.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    summary = tmp_path / "summary.md"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "REGISTRY_STATE": str(state_file),
        "GITHUB_STEP_SUMMARY": str(summary),
        "RELEASE_TAG": TAG,
        "RELEASE_GHCR_REPO": GHCR,
        "RELEASE_GHCR_DIGEST": NEW_GHCR,
        "RELEASE_DOCKERHUB_REPO": HUB,
        "RELEASE_DOCKERHUB_DIGEST": NEW_HUB,
        **(extra_env or {}),
    }
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise promote_release_images.sh")
    cmd = [bash, SCRIPT.as_posix(), *(args or [])]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    summary_text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return result, final_state, summary_text


@pytest.mark.parametrize("failure", ["", f"{HUB}:{TAG}", f"{HUB}:latest"])
def test_promote_and_recover_latest(tmp_path: Path, failure: str) -> None:
    result, state, summary = _run_script(
        tmp_path,
        _base_state(),
        extra_env={"FAIL_TARGET": failure},
    )
    refs = state["refs"]

    assert bool(result.returncode) == bool(failure), result.stderr
    assert refs[f"{GHCR}:{TAG}"] == NEW_GHCR
    assert refs[f"{HUB}:{TAG}"] == NEW_HUB
    assert refs[f"{GHCR}:latest"] == (OLD_GHCR if failure else NEW_GHCR)
    assert refs[f"{HUB}:latest"] == (OLD_HUB if failure else NEW_HUB)
    if failure != f"{HUB}:{TAG}":
        assert OLD_GHCR in summary
        assert OLD_HUB in summary
        assert "--prefer-index=false" in summary
    if failure == f"{HUB}:latest":
        assert summary.count("Restored") == 2


def test_single_arch_previous_latest_restores_exact_digest(tmp_path: Path) -> None:
    """Rolling back a single-arch old :latest must preserve its exact manifest digest."""
    state = _base_state()
    state["kinds"][f"{GHCR}@{OLD_GHCR}"] = "manifest"
    state["kinds"][f"{HUB}@{OLD_HUB}"] = "manifest"

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        extra_env={"FAIL_TARGET": f"{HUB}:latest"},
    )
    refs = final_state["refs"]

    assert result.returncode != 0
    assert refs[f"{GHCR}:latest"] == OLD_GHCR
    assert refs[f"{HUB}:latest"] == OLD_HUB
    assert summary.count("Restored") == 2
    assert (
        f"docker buildx imagetools create --prefer-index=false -t {GHCR}:latest {GHCR}@{OLD_GHCR}"
        in summary
    )


def test_version_mode_succeeds_even_when_latest_inspect_fails_with_500(tmp_path: Path) -> None:
    """Transient HTTP 500 on :latest lookup must never block version-tag promotion."""
    state = _base_state()
    state["inspect_failures"] = {f"{HUB}:latest": "HTTP 500 Internal Server Error"}

    version_result, after_version, version_summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "version"],
    )
    assert version_result.returncode == 0, version_result.stderr
    assert after_version["refs"][f"{GHCR}:{TAG}"] == NEW_GHCR
    assert after_version["refs"][f"{HUB}:{TAG}"] == NEW_HUB
    assert after_version["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert after_version["refs"][f"{HUB}:latest"] == OLD_HUB
    assert f"{GHCR}:{TAG}" in version_summary
    assert f"{HUB}:{TAG}" in version_summary

    # Even in combined mode, version tags are written before inspecting :latest.
    all_state = _base_state()
    all_state["inspect_failures"] = {f"{HUB}:latest": "HTTP 500 Internal Server Error"}
    all_result, after_all, all_summary = _run_script(tmp_path, all_state)
    assert all_result.returncode != 0
    assert after_all["refs"][f"{GHCR}:{TAG}"] == NEW_GHCR
    assert after_all["refs"][f"{HUB}:{TAG}"] == NEW_HUB
    assert after_all["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert after_all["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "failed to inspect previous `latest`" in all_summary


def test_check_latest_mode_is_rejected_so_latest_decisions_stay_serialized(tmp_path: Path) -> None:
    """Unlocked check-latest mode must not exist so :latest reads never race with in-flight rollbacks."""
    result, _, _ = _run_script(
        tmp_path,
        _base_state(),
        args=["--mode", "check-latest"],
    )
    assert result.returncode == 2
    assert "Unsupported mode: check-latest" in result.stderr


def test_latest_mode_guards_against_semver_downgrade(tmp_path: Path) -> None:
    """Older releases (including numeric semver v3.9.0 vs v3.10.0) must not downgrade :latest."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.9.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.9.0"] = NEW_HUB
    state["refs"][f"{GHCR}:v3.10.0"] = OLD_GHCR
    state["refs"][f"{HUB}:v3.10.0"] = OLD_HUB

    skipped_result, skipped_state, skipped_summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.9.0",
            "RELEASE_STABLE_TAGS": "v3.10.0 v3.9.0",
        },
    )
    assert skipped_result.returncode == 0, skipped_result.stderr
    assert skipped_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert skipped_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "newer image-ready stable release `v3.10.0`" in skipped_summary
    assert "Skipped `latest` promotion for `v3.9.0`" in skipped_summary

    # Conversely, v3.10.0 > v3.9.0 must advance :latest.
    advance_state = _base_state()
    advance_state["refs"][f"{GHCR}:v3.10.0"] = NEW_GHCR
    advance_state["refs"][f"{HUB}:v3.10.0"] = NEW_HUB
    advance_result, final_advance, _ = _run_script(
        tmp_path,
        advance_state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.10.0",
            "RELEASE_STABLE_TAGS": "v3.9.0",
        },
    )
    assert advance_result.returncode == 0, advance_result.stderr
    assert final_advance["refs"][f"{GHCR}:latest"] == NEW_GHCR
    assert final_advance["refs"][f"{HUB}:latest"] == NEW_HUB


def test_imageless_newer_github_release_does_not_block_latest(tmp_path: Path) -> None:
    """A newer GitHub Release without published Docker images must not block a ready release."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == NEW_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == NEW_HUB
    assert "ignoring newer stable release `v3.35.1`" in summary


def test_enabling_dockerhub_and_rerunning_older_release_preserves_ghcr_latest(tmp_path: Path) -> None:
    """Rerunning v3.35.0 after enabling Docker Hub must never downgrade GHCR :latest from v3.35.1."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB
    state["refs"][f"{GHCR}@{HIGHER_GHCR}"] = HIGHER_GHCR
    state["refs"][f"{GHCR}:v3.35.1"] = HIGHER_GHCR
    state["refs"][f"{GHCR}:latest"] = HIGHER_GHCR
    del state["refs"][f"{HUB}:latest"]

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == HIGHER_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == NEW_HUB
    assert f"`{GHCR}:latest`: skipped update — newer image-ready stable release `v3.35.1`" in summary
    assert f"no published image found at `{HUB}:v3.35.1`" in summary

    # If Docker Hub promotion fails in this state, GHCR :latest (never modified) stays untouched
    # while Docker Hub rolls back to its previous digest.
    fail_state = _base_state()
    fail_state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    fail_state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB
    fail_state["refs"][f"{GHCR}@{HIGHER_GHCR}"] = HIGHER_GHCR
    fail_state["refs"][f"{GHCR}:v3.35.1"] = HIGHER_GHCR
    fail_state["refs"][f"{GHCR}:latest"] = HIGHER_GHCR

    fail_result, after_fail, fail_summary = _run_script(
        tmp_path,
        fail_state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
            "FAIL_TARGET": f"{HUB}:latest",
            "FAIL_DIGEST": NEW_HUB,
        },
    )
    assert fail_result.returncode != 0
    assert after_fail["refs"][f"{GHCR}:latest"] == HIGHER_GHCR
    assert after_fail["refs"][f"{HUB}:latest"] == OLD_HUB
    assert fail_summary.count("Restored") == 1
    assert f"`{HUB}:latest`: Restored to `{OLD_HUB}`." in fail_summary


def test_partially_published_newer_release_converges_ghcr_and_advances_hub(tmp_path: Path) -> None:
    """Per-registry resolution converges GHCR to v3.35.1 while unblocking Docker Hub for v3.35.0."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB
    state["refs"][f"{GHCR}@{HIGHER_GHCR}"] = HIGHER_GHCR
    state["refs"][f"{GHCR}:v3.35.1"] = HIGHER_GHCR

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == HIGHER_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == NEW_HUB
    assert f"`{GHCR}:latest`: converging to newer image-ready stable release `v3.35.1`" in summary
    assert f"no published image found at `{HUB}:v3.35.1`" in summary

    # Partial failure when both registries were updated rolls back both to their previous digests.
    fail_result, rollback_state, rollback_summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
            "FAIL_TARGET": f"{HUB}:latest",
            "FAIL_DIGEST": NEW_HUB,
        },
    )
    assert fail_result.returncode != 0
    assert rollback_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert rollback_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert rollback_summary.count("Restored") == 2


def test_imageless_highest_falls_through_to_next_image_ready_higher_release(tmp_path: Path) -> None:
    """Ignoring an image-less v3.35.1 must still respect an image-ready v3.35.0 above v3.34.8."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.34.8"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.34.8"] = NEW_HUB
    state["refs"][f"{GHCR}:v3.35.0"] = OLD_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = OLD_HUB

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.34.8",
            "RELEASE_STABLE_TAGS": "v3.35.0 v3.35.1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "ignoring newer stable release `v3.35.1`" in summary
    assert "newer image-ready stable release `v3.35.0`" in summary
    assert "Skipped `latest` promotion for `v3.34.8`" in summary


def test_older_release_converges_latest_to_newer_image_ready_release_and_recovers(tmp_path: Path) -> None:
    """If an older release runs while a newer ready release is not yet active, :latest converges."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB
    state["refs"][f"{GHCR}@{HIGHER_GHCR}"] = HIGHER_GHCR
    state["refs"][f"{HUB}@{HIGHER_HUB}"] = HIGHER_HUB
    state["refs"][f"{GHCR}:v3.35.1"] = HIGHER_GHCR
    state["refs"][f"{HUB}:v3.35.1"] = HIGHER_HUB
    state["kinds"][f"{GHCR}@{HIGHER_GHCR}"] = "index"
    state["kinds"][f"{HUB}@{HIGHER_HUB}"] = "index"

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
        },
    )
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == HIGHER_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == HIGHER_HUB
    assert "Completed `latest` promotion/convergence for `v3.35.0`" in summary

    # Partial failure during convergence must roll back using the converged target digest.
    fail_result, rollback_state, rollback_summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
            "FAIL_TARGET": f"{HUB}:latest",
            "FAIL_DIGEST": HIGHER_HUB,
        },
    )
    assert fail_result.returncode != 0
    assert rollback_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert rollback_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert rollback_summary.count("Restored") == 2


def test_transient_error_inspecting_newer_release_fails_closed(tmp_path: Path) -> None:
    """A 500 error while checking a newer release tag must fail closed without downgrading :latest."""
    state = _base_state()
    state["refs"][f"{GHCR}:v3.35.0"] = NEW_GHCR
    state["refs"][f"{HUB}:v3.35.0"] = NEW_HUB
    state["refs"][f"{GHCR}@{HIGHER_GHCR}"] = HIGHER_GHCR
    state["refs"][f"{GHCR}:v3.35.1"] = HIGHER_GHCR
    state["inspect_failures"] = {f"{HUB}:v3.35.1": "HTTP 500 Internal Server Error"}

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
        extra_env={
            "RELEASE_TAG": "v3.35.0",
            "RELEASE_STABLE_TAGS": "v3.35.1",
        },
    )
    assert result.returncode != 0
    assert final_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "failed to inspect newer stable release" in summary


def test_rollback_inspect_failure_emits_manual_check_warning(tmp_path: Path) -> None:
    """If inspect_digest fails during rollback, summary must warn clearly instead of staying silent."""
    state = _base_state()
    # Call 1: initial inspect of GHCR:latest before promotion -> succeeds (OLD_GHCR).
    # Call 2: inspect inside promote() verification of GHCR:latest -> succeeds (NEW_GHCR).
    # Call 3: inspect of GHCR:latest inside recover_latest() -> fails with 503.
    state["inspect_failures"] = {
        f"{GHCR}:latest": {"on_call": 3, "error": "HTTP 503 Service Unavailable"},
    }

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        extra_env={"FAIL_TARGET": f"{HUB}:latest"},
    )
    assert result.returncode != 0
    assert final_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "manual check required" in summary.lower()
    assert "HTTP 503 Service Unavailable" in summary
    assert (
        f"docker buildx imagetools create --prefer-index=false -t {GHCR}:latest {GHCR}@{OLD_GHCR}"
        in summary
    )


@pytest.mark.parametrize(
    "not_found_error",
    [
        "404 Not Found",
        "MANIFEST_UNKNOWN: manifest unknown",
        "NAME_UNKNOWN: repository name not known",
        "ERROR: image Not Found in registry",
    ],
)
def test_first_release_handles_case_insensitive_not_found_errors(
    tmp_path: Path,
    not_found_error: str,
) -> None:
    state = _base_state()
    del state["refs"][f"{GHCR}:latest"]
    del state["refs"][f"{HUB}:latest"]
    state["not_found_error"] = not_found_error

    result, final_state, summary = _run_script(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert final_state["refs"][f"{GHCR}:latest"] == NEW_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == NEW_HUB
    assert "has no previous latest" in summary


def test_non_404_error_with_404_in_hex_digest_is_not_treated_as_first_release(
    tmp_path: Path,
) -> None:
    """A 500 error whose text happens to include '404' inside a hex digest must fail closed."""
    state = _base_state()
    state["refs"][f"{GHCR}:{TAG}"] = NEW_GHCR
    state["refs"][f"{HUB}:{TAG}"] = NEW_HUB
    state["inspect_failures"] = {
        f"{HUB}:latest": "HTTP 500 Internal Server Error for digest sha256:a404f" + "0" * 59,
    }

    result, final_state, summary = _run_script(
        tmp_path,
        state,
        args=["--mode", "latest"],
    )
    assert result.returncode != 0
    assert final_state["refs"][f"{GHCR}:latest"] == OLD_GHCR
    assert final_state["refs"][f"{HUB}:latest"] == OLD_HUB
    assert "has no previous latest" not in summary
    assert "failed to inspect previous `latest`" in summary
