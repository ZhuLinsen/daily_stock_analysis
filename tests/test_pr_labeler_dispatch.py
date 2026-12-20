"""Exercise manual PR labeling offline with the workflow's actual GitHub Script."""

import json
import shutil
import subprocess

import pytest

from tests.test_issue_pr_automation import workflow


def run_dispatches(*cases):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    step = workflow("pr-labeler.yml")["jobs"]["labeler"]["steps"][0]
    harness = """
    const cases = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const run = async (github, context, core, console) => {
    """ + step["with"]["script"] + """
    };
    async function check(c) {
      const result = {reads: [], writes: [], preview: ''};
      const context = {
        repo: {owner: 'org', repo: 'project'},
        eventName: 'workflow_dispatch', ref: c.ref ?? 'refs/heads/trunk',
        payload: {
          repository: {default_branch: 'trunk'},
          inputs: {pr_number: '42', ...c.inputs},
        },
      };
      const core = {
        setFailed(msg) { result.error = msg; }, info() {},
        summary: {
          addHeading() { return this; },
          addCodeBlock(text) { result.preview = text; return this; }, write() {},
        },
      };
      const endpoint = (name, fn) => opts => {
        if (opts.owner !== 'org' || opts.repo !== 'project' ||
            (opts.pull_number ?? opts.issue_number) !== 42) throw Error('unexpected PR');
        result.reads.push(name);
        return fn(opts);
      };
      const pulls = {
        get: endpoint('get', () => ({data: {state:'open', changed_files:1, ...c.pr}})),
        listFiles: endpoint('files', () => [{filename:'docs/guide.md', additions:12}]),
      };
      const issues = {
        listLabelsOnIssue: endpoint('labels', () => c.labels ?? ['AI','testing','size/M','size/custom','pinned']),
        listEvents: endpoint('events', () => [
          {event:'labeled', label:{name:'ai'}, created_at:'2025-01-01',
           actor:{type:'Bot', login:'github-actions[bot]'}},
          {event:'labeled', label:{name:'testing'}, created_at:'2025-01-01',
           actor:{type:'User', login:'maintainer'}},
        ]),
        removeLabel: ({name}) => result.writes.push('-'+name),
        addLabels: ({labels}) => result.writes.push(...labels),
      };
      const github = {rest:{issues,pulls}, paginate:(fn, opts) => fn(opts)};
      await run(github, context, core, {log() {}});
      return result;
    }
    Promise.all(cases.map(check)).then(results => console.log(JSON.stringify(results)));
    """
    result = subprocess.run(
        [node, "-e", harness], input=json.dumps(cases), encoding="utf-8",
        capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_dispatch_is_opt_in_and_previews_cannot_cancel_writers():
    wf = workflow("pr-labeler.yml")
    inputs = wf["on"]["workflow_dispatch"]["inputs"]
    assert inputs["pr_number"]["required"] == "true"
    assert inputs["apply_changes"]["type"] == "boolean"
    assert inputs["apply_changes"]["default"] == "false"
    job = wf["jobs"]["labeler"]
    group = job["concurrency"]["group"]
    assert "github.event_name == 'workflow_dispatch' && !inputs.apply_changes && 'preview-'" in group
    assert "github.event.pull_request.number || inputs.pr_number" in group
    assert [s["uses"] for s in job["steps"]] == ["actions/github-script@v8"]
    assert "${{" not in job["steps"][0]["with"]["script"]


def test_live_preview_and_apply_agree_and_preserve_manual_labels():
    preview, explicit_false, applied, up_to_date, truncated = run_dispatches(
        {}, {"inputs": {"apply_changes": "false"}}, {"inputs": {"apply_changes": "true"}},
        {"labels": ["documentation", "size/S"]},
        {"pr": {"changed_files": 3001, "additions": 500, "deletions": 40}},
    )
    assert preview == explicit_false == {
        "reads": ["get", "files", "labels", "events"], "writes": [],
        "preview": "Add: documentation, size/S\nRemove: size/M, AI",
    }
    assert applied["writes"] == ["-size/M", "-AI", "documentation", "size/S"]
    assert up_to_date["preview"] == "Add: (none)\nRemove: (none)"
    assert truncated["preview"] == "Add: documentation, size/XL\nRemove: size/M"
    assert not truncated["writes"]


def test_dispatch_rejects_invalid_numbers_other_refs_and_closed_prs_before_writes():
    live = {"apply_changes": "true"}
    invalid = [
        {"inputs": {**live, "pr_number": value}}
        for value in ("", "-1", "0", "42.0", "4e1", "42,43", "42\n", "9007199254740992")
    ]
    invalid.extend({"inputs": live, "ref": ref} for ref in ("refs/heads/other", "refs/tags/trunk"))
    *rejected, closed = run_dispatches(*invalid, {"inputs": live, "pr": {"state": "closed"}})
    for result in rejected:
        assert result["error"] and not result["reads"] and not result["writes"]
    assert "not open" in closed["error"]
    assert closed["reads"] == ["get"] and not closed["writes"]
