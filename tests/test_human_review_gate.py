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


def run(pulls, event=None, *, before=None, schedule=False, history=(), fresh=None,
        initial=None, operations=False, signal=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script requires node")
    targets = WORKFLOW["jobs"]["targets"]["steps"][0]["with"]["script"]
    script = WORKFLOW["jobs"]["declaration"]["steps"][0]["with"]["script"]
    js = """
    const {pulls, event, before, schedule, history, fresh, initial, operations, signal} =
      JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const writes = [];
    const changes = [];
    const core = {setFailed: message => changes.push(['error', message])};
    const find = n => pulls.find(pr => pr.number === n);
    const source = signal || (event && {event:'pull_request', head_sha:event.head.sha,
      display_title:'Review ' + event.head.sha + ' from ' + (before || 'none'), pull_requests:[]});
    const context = {repo:{owner:'owner', repo:'repo'},
      eventName: schedule ? 'schedule' : source ? 'workflow_run' : 'workflow_dispatch',
      payload:{workflow_run:source}};
    const now = Date.parse('2026-12-25T00:00:00Z');
    Date.now = () => now;
    const issues = {
      listEvents() {},
      addLabels: async p => {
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
      graphql: async (query, {id}) => {
        if (!query.includes('convertPullRequestToDraft(input: {pullRequestId: $id})')) {
          throw Error('Unexpected mutation');
        }
        const pr = pulls.find(row => row.node_id === id);
        if (!pr || pr.draft || pr.state !== 'open') throw Error('Invalid draft target');
        if (pr.denied) throw Error('Forbidden');
        changes.push(['draft',pr.number]);
        pr.draft = true;
        return {convertPullRequestToDraft:{pullRequest:{isDraft:true}}};
      },
      rest:{issues, pulls:{
        list() {},
        get:async p => ({data:fresh || pulls.find(pr => pr.number === p.pull_number)}),
        update:async p => {
          changes.push([p.state, p.pull_number]);
          pulls.find(pr => pr.number === p.pull_number).state = p.state;
        },
      }, repos:{createCommitStatus: async s => writes.push(s)}},
      paginate: async (fn, opts) => {
        if (fn === issues.listEvents) return history;
        if (opts.state !== 'open' || opts.base !== 'main') throw Error('Wrong pull request scope');
        return ((planning && initial) || pulls).filter(pr => pr.state === "open");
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
                                                history=history, fresh=fresh, initial=initial, operations=operations,
                                                signal=signal)),
        capture_output=True, encoding="utf-8", check=True, timeout=20,
    )
    if operations:
        return json.loads(result.stdout)
    return [(s["sha"], s["context"], s["state"]) for s in json.loads(result.stdout)]


def pr(sha, body, number=42, labeled=False):
    return {"head": {"sha": sha}, "body": body, "number": number, "base": {"ref": "main"},
            "node_id": f"PR_{number}", "draft": False,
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
    assert run([unchecked, old], old) == [pending, failed]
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
    assert run(rows, moved, before=previous, operations=True) == [["add", 52, "needs-human-review"], ["draft", 52]]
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


def test_draft_is_one_way_and_per_pr_even_on_a_shared_head():
    missing = pr("head", BOX, labeled=True)
    valid = dict(pr("head", CHECKED, number=43, labeled=True), draft=True)
    owner = dict(pr("head", None, number=44), user={"id": 42829555})
    rows = [missing, valid, owner, pr("head", CHECKED, number=45)]
    assert run(rows, missing, operations=True) == [["draft", 42], ["remove", 43, "needs-human-review"]]
    assert run([missing], operations=True) == [["draft", 42]]
    assert run([dict(missing, draft=True)], operations=True) == []
    assert run([dict(missing, draft=True, labels=[])], operations=True) == [["add", 42, "needs-human-review"]]
    assert "markPullRequestReadyForReview" not in WORKFLOW["jobs"]["declaration"]["steps"][0]["with"]["script"]


def test_recheck_before_converting_a_live_pr():
    row = pr("head", BOX, labeled=True)
    assert run([row], row, fresh=dict(row, updated_at="new"), operations=True) == [["draft", 42]]
    for changed in ({"body": CHECKED}, {"head": {"sha": "moved"}}, {"base": {"ref": "dev"}},
                    {"labels": []}, {"state": "closed"}, {"draft": True}, {"user": {"id": 42829555}}):
        assert run([row], row, fresh={**row, **changed}, operations=True) == []


def test_draft_error_is_visible_without_skipping_other_prs_or_weakening_the_gate():
    denied = dict(pr("head", BOX), denied=True)
    rows = [denied, pr("head", None, number=43, labeled=True)]
    add, error, draft = run(rows, operations=True)
    assert add == ["add", 42, "needs-human-review"]
    assert error[0] == "error" and "#42" in error[1] and "Forbidden" in error[1]
    assert draft == ["draft", 43]
    assert run(rows)[-1] == ("head", "human-review", "failure")


def test_seven_day_grace_and_final_live_check():
    label = "needs-human-review"
    waiting = pr("head", BOX, labeled=True)
    ready = pr("head", CHECKED, number=43, labeled=True)
    stamp = {"event": "labeled", "label": {"name": label}, "actor": {"login": "github-actions[bot]"},
             "created_at": "2026-12-18T00:00:00Z"}

    def sweep(*, history=(stamp,), fresh=None, schedule=True):
        return run([waiting], schedule=schedule, history=history, fresh=fresh, operations=True)

    assert run([pr("head", BOX)], schedule=True, operations=True) == [["add", 42, label], ["draft", 42]]
    assert run([ready], operations=True) == [["remove", 43, label]]
    assert sweep(schedule=False) == [["draft", 42]]
    assert sweep(history=[dict(stamp, created_at="2026-12-18T00:00:01Z")]) == [["draft", 42]]
    assert sweep() == [["closed", 42]]
    assert run([dict(waiting, draft=True)], schedule=True, history=[stamp], operations=True) == [["closed", 42]]
    reset = [["remove", 42, label], ["add", 42, label], ["draft", 42]]
    assert sweep(history=[stamp, {"event": "reopened"}]) == reset
    assert sweep(history=[stamp, {"event": "base_ref_changed"}]) == reset
    assert sweep(history=[dict(stamp, actor={"login": "other"})]) == reset
    assert run([waiting, ready], schedule=True, history=[stamp], operations=True) == [
        ["closed", 42], ["remove", 43, label],
    ]
    for changed in ({"body": CHECKED}, {"head": {"sha": "moved"}}, {"base": {"ref": "dev"}},
                    {"labels": []}, {"state": "closed"}, {"updated_at": "new"}):
        assert sweep(fresh={**waiting, **changed}) == []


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


def test_sweep_rechecks_surviving_pr_status_on_shared_commit():
    stamp = {"event": "labeled", "label": {"name": "needs-human-review"},
             "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-18T00:00:00Z"}
    waiting = pr("head", BOX, labeled=True)
    ready = pr("head", CHECKED, number=43, labeled=True)
    failed = ("head", "human-review", "failure")
    success = ("head", "human-review", "success")
    assert run([waiting, ready], schedule=True, history=[stamp]) == [failed, success]
    pending = pr("head", BOX, number=44)
    assert run([waiting, ready, pending], schedule=True, history=[stamp])[-1] == failed
    assert run([waiting], schedule=True, history=[stamp]) == [failed]


def test_only_owner_authored_pr_is_exempt():
    label = "needs-human-review"
    stamp = {"event": "labeled", "label": {"name": label},
             "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-01T00:00:00Z"}
    owner = dict(pr("head", None, labeled=True), user={"id": 42829555, "login": "ZhuLinsen"})
    other = dict(pr("head", BOX, number=43), user={"id": 1, "login": "ZhuLinsen"},
                 author_association="OWNER")
    assert run([owner], schedule=True, history=[stamp], operations=True) == [["remove", 42, label]]
    assert run([owner], schedule=True) == [("head", "human-review", "success")]
    assert run([dict(owner, body=BOX, labels=[], draft=True)], operations=True) == []
    assert run([owner, other], owner)[-1] == ("head", "human-review", "failure")
    assert run([other], owner, operations=True) == [["add", 43, label], ["draft", 43]]
    assert run([other], schedule=True)[-1] == ("head", "human-review", "failure")
    assert run([owner, dict(other, labels=owner["labels"])],
               schedule=True, history=[stamp])[-1] == ("head", "human-review", "success")
