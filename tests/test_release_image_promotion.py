"""Exercise version promotion and recovery against an isolated registry model."""

import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "promote_release_images.sh"
GHCR = "ghcr.io/example/dsa"
HUB = "docker.io/example/dsa"
NEW_GHCR = "sha256:" + "1" * 64
NEW_HUB = "sha256:" + "2" * 64
OLD_GHCR = "sha256:" + "3" * 64
OLD_HUB = "sha256:" + "4" * 64
TAG = "v1.2.3"

FAKE_DOCKER = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

state_file = Path(os.environ["REGISTRY_STATE"])
state = json.loads(state_file.read_text())
command, *args = sys.argv[3:]
if command == "inspect":
    ref = args[0]
    if ref not in state:
        sys.exit("manifest unknown")
    print(json.dumps(state[ref]))
elif command == "create":
    _, target, source = args
    digest = state[source]
    state[target] = digest
    state_file.write_text(json.dumps(state))
    if target == os.environ.get("FAIL_TARGET") and digest == os.environ["RELEASE_DOCKERHUB_DIGEST"]:
        sys.exit("simulated failure after registry write")
else:
    sys.exit("unexpected command")
"""


@pytest.mark.parametrize("failure", ["", f"{HUB}:{TAG}", f"{HUB}:latest"])
def test_promote_and_recover_latest(tmp_path, failure):
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    state_file = tmp_path / "registry.json"
    state_file.write_text(json.dumps({
        f"{GHCR}@{NEW_GHCR}": NEW_GHCR,
        f"{HUB}@{NEW_HUB}": NEW_HUB,
        f"{GHCR}@{OLD_GHCR}": OLD_GHCR,
        f"{HUB}@{OLD_HUB}": OLD_HUB,
        f"{GHCR}:latest": OLD_GHCR,
        f"{HUB}:latest": OLD_HUB,
    }), encoding="utf-8")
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
        "FAIL_TARGET": failure,
    }
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    state = json.loads(state_file.read_text())

    assert bool(result.returncode) == bool(failure), result.stderr
    assert state[f"{GHCR}:{TAG}"] == NEW_GHCR
    assert state[f"{HUB}:{TAG}"] == NEW_HUB
    assert state[f"{GHCR}:latest"] == (OLD_GHCR if failure else NEW_GHCR)
    assert state[f"{HUB}:latest"] == (OLD_HUB if failure else NEW_HUB)
    assert OLD_GHCR in summary.read_text()
    assert OLD_HUB in summary.read_text()
    if failure == f"{HUB}:latest":
        assert summary.read_text().count("Restored") == 2
