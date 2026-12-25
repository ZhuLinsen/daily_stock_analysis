"""Run the actual workflow script against GitHub metadata fixtures, offline."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


GITHUB = Path(__file__).resolve().parents[1] / ".github"
WORKFLOW = yaml.load(
    (GITHUB / "workflows/human-review.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
)
BOX = next(
    line for line in (GITHUB / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8").splitlines()
    if line.startswith("- [ ] **真人核验")
)
CHECKED = BOX.replace("[ ]", "[x]")


def run(pulls, event=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script requires node")
    script = WORKFLOW["jobs"]["declaration"]["steps"][0]["with"]["script"]
    js = """
    const {pulls, event} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const writes = [];
    const context = {repo:{owner:'owner', repo:'repo'}, payload:{pull_request:event}};
    const github = {
      rest:{pulls:{list() {}}, repos:{createCommitStatus: async s => writes.push(s)}},
      paginate: async (fn, opts) => {
        if (opts.state !== 'open' || opts.base !== 'main') throw Error('Wrong pull request scope');
        return pulls;
      }
    };
    (async () => {
    """ + script + """
    })().then(() => console.log(JSON.stringify(writes)));
    """
    result = subprocess.run(
        [node, "-e", js], input=json.dumps({"pulls": pulls, "event": event}),
        capture_output=True, encoding="utf-8", check=True, timeout=20,
    )
    return [(s["sha"], s["context"], s["state"]) for s in json.loads(result.stdout)]


def pr(sha, body):
    return {"head": {"sha": sha}, "body": body}


def test_metadata_only_and_rechecks():
    assert WORKFLOW["permissions"] == {"pull-requests": "read", "statuses": "write"}
    trigger = WORKFLOW["on"]["pull_request_target"]
    assert trigger["branches"] == ["main"]
    assert {"opened", "synchronize", "reopened", "edited", "ready_for_review"} <= set(trigger["types"])
    assert "workflow_dispatch" in WORKFLOW["on"]
    steps = WORKFLOW["jobs"]["declaration"]["steps"]
    assert len(steps) == 1 and steps[0]["uses"].startswith("actions/github-script@")
    assert "${{" not in steps[0]["with"]["script"]


def test_manual_backfill_checks_only_explicit_declarations():
    valid = [
        CHECKED,
        "intro\r\n" + CHECKED.replace("[x]", "[X]"),
        CHECKED.replace("必填 / Required", "必填"),
        "- [x] 真人已逐行阅读并理解全部 diff，能独立解释改动并承担维护责任。",
        "- [x] **Human review (required)**: I have read and understood every line of the final "
        "`git diff`, can explain the change independently, and take maintenance responsibility.",
        "- [x] The human author has reviewed the complete diff, verified the key behavior "
        "and accepted maintenance responsibility.",
    ]
    invalid = [
        None, "", BOX, BOX.replace("必填 / Required", "必填"),
        "- [ ] 真人已逐行阅读并理解全部 diff，能独立解释改动并承担维护责任。",
        "- [x] AI assistance used", "- [x] Human review: pending",
        "- [x] Tests passed\n" + BOX, CHECKED + "\n" + BOX, "> " + CHECKED,
        "    " + CHECKED, "<!--\n" + CHECKED + "\n-->", "```md\n" + CHECKED + "\n```",
        "~~~\n" + CHECKED + "\n~~~", "~~" + CHECKED + "~~",
    ]
    rows = [pr(str(i), body) for i, body in enumerate(valid + invalid)]
    assert run(rows) == [
        (str(i), "human-review", "success" if i < len(valid) else "failure")
        for i in range(len(rows))
    ]


def test_latest_body_wins_and_same_sha_cannot_overwrite_failure():
    old = pr("head", CHECKED)
    unchecked = pr("head", BOX)
    pending = ("head", "human-review", "pending")
    failed = ("head", "human-review", "failure")
    assert run([unchecked, pr("other", CHECKED)], old) == [pending, failed]
    assert run([old], unchecked) == [pending, ("head", "human-review", "success")]
    assert run([unchecked, old], old) == [pending, failed]
    assert run([pr("new-head", CHECKED)], old) == [pending]
