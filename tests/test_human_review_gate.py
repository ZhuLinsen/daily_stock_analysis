"""Run the actual workflow script against GitHub metadata fixtures, offline."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


GITHUB = Path(__file__).resolve().parents[1] / ".github"
SIGNAL = yaml.load(
    (GITHUB / "workflows/human-review-signal.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
)
WORKFLOW = yaml.load(
    (GITHUB / "workflows/human-review.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
)
BOX = next(
    line for line in (GITHUB / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8").splitlines()
    if line.startswith("- [ ] **真人核验")
)
CHECKED = BOX.replace("[ ]", "[x]")


def run(pulls, event=None, *, before=None, schedule=False, fresh=None,
        initial=None, operations=False, signal=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script requires node")
    targets = WORKFLOW["jobs"]["targets"]["steps"][0]["with"]["script"]
    script = WORKFLOW["jobs"]["declaration"]["steps"][0]["with"]["script"]
    js = """
    const {pulls, event, before, schedule, fresh, initial, operations, signal} =
      JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const writes = [];
    const changes = [];
    const core = {setFailed: message => changes.push(['error', message]),
                  warning: message => changes.push(['warning', message])};
    const find = n => pulls.find(pr => pr.number === n);
    const source = signal || (event && {event:'pull_request', head_sha:event.head.sha,
      display_title:'Review ' + event.head.sha + ' from ' + (before || 'none'), pull_requests:[]});
    const context = {repo:{owner:'owner', repo:'repo'},
      eventName: schedule ? 'schedule' : source ? 'workflow_run' : 'workflow_dispatch',
      payload:{workflow_run:source}};
    const issues = {
      addLabels: async p => {
        if (find(p.issue_number).labelDenied) throw Error('Label denied');
        changes.push(['add',p.issue_number,p.labels[0]]);
        find(p.issue_number).labels.push({name:p.labels[0]});
      },
      removeLabel: async p => {
        changes.push(['remove',p.issue_number,p.name]);
        const pr = find(p.issue_number);
        pr.labels = pr.labels.filter(item => item.name !== p.name);
      },
    };
    let planning = true;
    const github = {
      rest:{issues, pulls:{
        list() {},
        get:async p => {
          const pr = find(p.pull_number);
          if (fresh) Object.assign(pr, fresh);
          return {data:pr};
        },
        update:async p => {
          if (find(p.pull_number).denied) throw Error('Forbidden');
          changes.push([p.state, p.pull_number]);
          pulls.find(pr => pr.number === p.pull_number).state = p.state;
        },
      }, repos:{createCommitStatus: async s => writes.push(s)}},
      paginate: async (fn, opts) => {
        if (opts.state !== 'open' || opts.base !== 'main') throw Error('Wrong pull request scope');
        return ((planning && initial) || pulls).filter(pr => pr.state === "open" && pr.base.ref === opts.base);
      }
    };
    const plan = async () => {
    """ + targets + """
    };
    const execute = async () => {
    """ + script + """
    };
    (async () => {
      const heads = await plan();
      planning = false;
      for (const head of heads) {
        process.env.REVIEW_SHA = head;
        await execute();
      }
      console.log(JSON.stringify(operations ? changes : writes));
    })();
    """
    result = subprocess.run(
        [node, "-e", js], input=json.dumps(dict(pulls=pulls, event=event, before=before, schedule=schedule,
                                                fresh=fresh, initial=initial, operations=operations,
                                                signal=signal)),
        capture_output=True, encoding="utf-8", check=True, timeout=20,
    )
    if operations:
        return json.loads(result.stdout)
    return [(s["sha"], s["context"], s["state"]) for s in json.loads(result.stdout)]


def pr(sha, body, number=42, labeled=False):
    return {"head": {"sha": sha}, "body": body, "number": number, "base": {"ref": "main"},
            "user": {"id": 123}, "draft": False,
            "labels": [{"name": "needs-human-review"}] if labeled else [], "state": "open"}


def test_metadata_only_and_rechecks():
    assert WORKFLOW["permissions"] == {"pull-requests": "read"}
    job = WORKFLOW["jobs"]["declaration"]
    assert job["permissions"] == {"pull-requests": "write", "statuses": "write"}
    assert job["concurrency"]["group"] == "human-review-${{ matrix.sha }}"
    assert job["concurrency"]["cancel-in-progress"] == "false"
    assert "schedule" in WORKFLOW["on"]
    assert WORKFLOW["on"]["workflow_run"] == {"workflows": [SIGNAL["name"]], "types": ["requested"]}
    assert "pull_request_target" not in WORKFLOW["on"]
    assert SIGNAL["permissions"] == {}
    assert set(SIGNAL["on"]) == {"pull_request"}
    assert SIGNAL["run-name"] == "Review ${{ github.event.pull_request.head.sha }} from ${{ github.event.before || 'none' }}"
    steps = SIGNAL["jobs"]["signal"]["steps"]
    assert len(steps) == 1 and set(steps[0]) == {"run"} and steps[0]["run"].startswith("echo ")
    assert "${{" not in steps[0]["run"]
    trigger = SIGNAL["on"]["pull_request"]
    assert trigger["branches"] == ["main"]
    assert set(trigger["types"]) == {
        "opened", "synchronize", "reopened", "edited", "ready_for_review", "converted_to_draft", "closed",
    }
    assert "workflow_dispatch" in WORKFLOW["on"]
    for entry in WORKFLOW["jobs"].values():
        steps = entry["steps"]
        assert len(steps) == 1 and steps[0]["uses"].startswith("actions/github-script@")
        assert "${{" not in steps[0]["with"]["script"]


def test_manual_backfill_checks_only_explicit_declarations():
    valid = [
        CHECKED,
        "```html\n<!--\n```\n" + CHECKED,
        "<pre class='demo'>\n" + BOX + "\n</pre>\n" + CHECKED,
        "<!--\n```\n-->\n" + CHECKED,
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
        "<PRE>\n" + CHECKED + "\n</PRE>",
        "- [ ] 真人已逐行阅读并理解全部 diff，能独立解释改动并承担维护责任。",
        "- [x] AI assistance used", "- [x] Human review: pending",
        "- [x] Tests passed\n" + BOX, CHECKED + "\n" + BOX, "> " + CHECKED,
        "    " + CHECKED, "<!--\n" + CHECKED + "\n-->", "```md\n" + CHECKED + "\n```",
        "~~~\n" + CHECKED + "\n~~~", "~~" + CHECKED + "~~",
    ]
    rows = [pr(str(i), body, number=i) for i, body in enumerate(valid + invalid)]
    assert run(rows) == [
        (str(i), "human-review", "success" if i < len(valid) else "failure")
        for i in range(len(rows))
    ]


def test_existing_english_ownership_declaration_requires_the_full_checked_statement():
    line = ("- [x] I read and understood the full diff, verified the key behavior, "
            "and take responsibility for the contribution.")
    bodies = [
        line,
        line.replace("[x]", "[ ]"),
        line.split(", and take")[0],
        line + " Review still pending.",
        line + "\n" + CHECKED,
        "```md\n" + line + "\n```",
    ]
    rows = [pr(str(i), body, number=i) for i, body in enumerate(bodies)]
    assert [state for _, _, state in run(rows)] == ["success"] + ["failure"] * 5


def test_latest_body_wins_and_same_sha_cannot_overwrite_failure():
    old = pr("head", CHECKED)
    unchecked = pr("head", BOX, number=43)
    pending = ("head", "human-review", "pending")
    failed = ("head", "human-review", "failure")
    assert run([unchecked, pr("other", CHECKED)], old) == [pending, failed]
    assert run([old], unchecked) == [pending, ("head", "human-review", "success")]
    assert run([unchecked, old], old) == [pending, failed, ("head", "human-review", "success")]
    assert run([pr("new-head", CHECKED)], old) == []
    assert run([pr("new-head", CHECKED)], old, initial=[old]) == []
    assert run([unchecked], initial=[old]) == [failed]
    assert run([old], initial=[unchecked]) == [("head", "human-review", "success")]


def test_fork_signal_and_previous_shared_commit_only_recheck_live_prs():
    current, previous = "a" * 40, "b" * 40
    moved = pr(current, BOX, number=52)
    old = pr(previous, CHECKED)
    rows = [moved, old, pr("c" * 40, BOX, number=53)]
    assert run(rows, moved, before=previous) == [
        (current, "human-review", "pending"), (current, "human-review", "failure"),
        (previous, "human-review", "success"),
    ]
    assert run(rows, moved, before=previous, operations=True) == [["add", 52, "needs-human-review"], ["closed", 52]]
    assert run([old], moved, before=previous) == [(previous, "human-review", "success")]
    assert run([], moved, before=previous) == []


def test_signal_cannot_supply_a_verdict_or_publish_to_an_unrelated_commit():
    head = "d" * 40
    row = pr(head, BOX)
    source = {"event": "pull_request", "head_sha": head, "pull_requests": [],
              "display_title": "not a valid title", "conclusion": "success", "body": CHECKED}
    assert run([row], signal=source)[-1] == (head, "human-review", "failure")
    assert run([row], signal=dict(source, event="push")) == []
    assert run([row], signal=dict(source, head_sha="e" * 40)) == []
    assert run([row], signal=dict(source, head_sha="e" * 40,
                                  display_title=f"Review {head} from none")) == [(head, "human-review", "failure")]


@pytest.mark.parametrize("trigger", ["event", "manual", "schedule"])
@pytest.mark.parametrize("draft", [False, True])
def test_close_on_first_check_including_existing_and_draft_prs(trigger, draft):
    missing = dict(pr("head", BOX), draft=draft)
    opts = dict(event=missing if trigger == "event" else None, schedule=trigger == "schedule", operations=True)
    assert run([missing], **opts) == [["add", 42, "needs-human-review"], ["closed", 42]]
    assert run([dict(missing, labels=[{"name": "needs-human-review"}])], **opts) == [["closed", 42]]
    assert run([dict(missing, base={"ref": "dev"})], **opts) == []
    assert run([dict(missing, state="closed")], **opts) == []
    assert run([dict(missing, body=CHECKED)], **opts) == []


def test_recheck_before_close_and_reopen_with_valid_declaration():
    row = pr("head", BOX, labeled=True)
    for changed in ({"head": {"sha": "moved"}}, {"base": {"ref": "dev"}}, {"state": "closed"}):
        assert run([row], row, fresh=changed, operations=True) == []
    for changed in ({"body": CHECKED}, {"user": {"id": 42829555}}):
        assert run([row], row, fresh=changed, operations=True) == [["remove", 42, "needs-human-review"]]
        assert run([row], row, fresh=changed)[-1] == ("head", "human-review", "success")
    ready = dict(row, body=CHECKED, draft=True)
    assert run([ready], ready, operations=True) == [["remove", 42, "needs-human-review"]]
    assert run([row], row, fresh={"user": None}, operations=True)[0][0] == "error"
    assert run([row], row, fresh={"updated_at": "new"}, operations=True) == [["closed", 42]]


def test_label_failure_does_not_prevent_live_check_or_closure():
    missing = dict(pr("head", None), labelDenied=True)
    warning, close = run([missing], operations=True)
    assert warning[0] == "warning" and "Label denied" in warning[1]
    assert close == ["closed", 42]
    assert len(run([missing], fresh={"body": CHECKED}, operations=True)) == 1


def test_close_error_keeps_shared_status_failed_and_continues():
    denied = dict(pr("head", BOX, labeled=True), denied=True)
    rows = [denied, pr("head", None, number=43, labeled=True), pr("head", CHECKED, number=44)]
    error, close = run(rows, operations=True)
    assert error[0] == "error" and "#42" in error[1] and "Forbidden" in error[1]
    assert close == ["closed", 43]
    assert run(rows)[-1] == ("head", "human-review", "failure")


def test_inline_ticks_are_not_open_fences():
    bodies = [
        "```git diff``` was checked\n" + CHECKED,
        "   ```` ``` ````\n" + CHECKED,
        "````code````\n" + CHECKED,
        "```python\n" + CHECKED,
        "~~~lang`example\n" + CHECKED,
        "````md\n```\n" + CHECKED,
    ]
    assert [state for _, _, state in run([pr(str(i), text, number=i) for i, text in enumerate(bodies)])] == [
        "success", "success", "success", "failure", "failure", "failure",
    ]


def test_recheck_surviving_pr_status_on_shared_commit():
    missing = pr("head", BOX, labeled=True)
    valid = dict(pr("head", CHECKED, number=43, labeled=True), draft=True)
    rows = [missing, valid, pr("head", CHECKED, number=45)]
    assert run(rows, operations=True) == [["closed", 42], ["remove", 43, "needs-human-review"]]
    failed = ("head", "human-review", "failure")
    success = ("head", "human-review", "success")
    assert run(rows, schedule=True) == [failed, success]
    assert run([missing], schedule=True) == [failed]


def test_only_owner_authored_pr_is_exempt():
    label = "needs-human-review"
    owner = dict(pr("head", None, labeled=True), user={"id": 42829555, "login": "ZhuLinsen"})
    other = dict(pr("head", BOX, number=43), user={"id": 1, "login": "ZhuLinsen"},
                 author_association="OWNER")
    assert run([owner], schedule=True, operations=True) == [["remove", 42, label]]
    assert run([owner], schedule=True) == [("head", "human-review", "success")]
    assert run([dict(owner, body=BOX, labels=[], draft=True)], operations=True) == []
    assert run([owner, other], owner, operations=True) == [
        ["remove", 42, label], ["add", 43, label], ["closed", 43],
    ]
    assert run([owner, other], owner)[-1] == ("head", "human-review", "success")
    assert run([other], schedule=True)[-1] == ("head", "human-review", "failure")
