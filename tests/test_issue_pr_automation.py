"""Run the actual GitHub Script steps offline with a recording GitHub client."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def run_script(step, scenarios):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    script = step["with"]["script"]
    harness = """
    const cases = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const core = {info() {}, warning() {}, error() {}, setFailed(msg) {throw Error(msg)}};
    const run = async (github, context, process, console) => {
    """ + script + """
    };
    async function check(c) {
      const writes = [];
      const issue = {state:'open', number:42, labels:['stale'], updated_at:'2020-01-01', ...c.issue};
      const stamp = '2020-02-01T00:00:00Z';
      const events = [{event:'labeled', label:{name:'stale'}, created_at:stamp}, ...(c.events || [])];
      const issues = {
        get: async () => ({data:issue}),
        listForRepo: () => [issue],
        listLabelsOnIssue: () => c.labels || [],
        listEvents: () => c.events || [],
        listEventsForTimeline: () => events,
        listComments: ({since}) => c.reply && Date.parse(since)<Date.parse(stamp)
          ? [{user:{type:'User'},created_at:stamp}] : [],
        removeLabel: ({name}) => writes.push('-'+name),
        addLabels: ({labels}) => writes.push(...labels),
        update: ({state}) => writes.push(state),
        createComment: () => writes.push('comment'),
      };
      const pulls = {listFiles: () => [{filename:c.path, additions:1}]};
      let scans = 0;
      const github = {
        rest:{issues,pulls}, paginate:(fn,opts) => fn(opts),
        graphql: (query, vars) => {
          if (vars.number === 42 && query.includes('lastEditedAt')) {
            const lastEditedAt = scans > 1 && c.lateEdit ? stamp : c.lastEditedAt ?? null;
            return {repository:{issue:{lastEditedAt}}};
          }
          const pageInfo = {hasNextPage:false};
          if (vars.after === 'first-page' && vars.number === 1 && query.includes('closingIssuesReferences')) {
            const nodes = [{number:42,repository:{nameWithOwner:c.nextRepo}}];
            const refs = 'nextRefs' in c ? c.nextRefs : {pageInfo,nodes};
            return {repository:{pullRequest:{closingIssuesReferences:refs}}};
          }
          scans++;
          const nodes = c.pinned || (scans > 1 && c.latePin) ? [{issue:{number:42}}] : [];
          const refs = 'refs' in c ? c.refs : {
            nodes:[], pageInfo:c.nextRepo ? {hasNextPage:true,endCursor:'first-page'} : pageInfo,
          };
          const pr = {number:1,body:scans > 1 ? c.lateRef : c.ref,closingIssuesReferences:refs};
          const missing = scans > 1 ? c.lateNull : c.initialNull;
          return {repository:{
            pinnedIssues:{pageInfo,nodes:missing === 'pins' ? null : nodes},
            pullRequests:{pageInfo,nodes:missing === 'prs' ? null : [pr,...(c.extraPRs || [])]},
          }};
        },
      };
      const context = {repo:{owner:'org',repo:'project'},payload:{pull_request:{number:1,...c.pr}}};
      await run(github, context, {env:{STALE_WRITE:c.write}}, {log() {}});
      return writes;
    }
    Promise.all(cases.map(check)).then(results => console.log(JSON.stringify(results)));
    """
    result = subprocess.run(
        [node, "-e", harness], input=json.dumps(scenarios), encoding="utf-8",
        capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_label_tokens_and_provenance():
    wf = workflow("pr-labeler.yml")
    job = wf["jobs"]["labeler"]
    assert "edited" in wf["on"]["pull_request_target"]["types"]
    assert "github.event.changes.base != null" in job["if"]
    assert "concurrency" in job and "concurrency" not in wf
    step = job["steps"][0]
    bot = {"event": "labeled", "label": {"name": "ai"}, "created_at": "2020-01-01",
           "actor": {"type": "Bot", "login": "github-actions[bot]"}}
    cases = [
        {"path": "main.py"}, {"path": "daily_report.py"}, {"path": "docker/Dockerfile"},
        {"path": "src/backtest.py"}, {"path": "src/market_analyzer.py"},
        {"path": "web/AIClient.test.ts"}, {"path": "tests/test_ai_review.py"},
        {"path": "main.py", "labels": ["ai"], "events": [bot]},
        {"path": "main.py", "labels": ["ai"], "events": [{**bot, "created_at": ""}, bot]},
        {"path": "main.py", "labels": ["ai"], "events": [bot], "pr": {"changed_files": 3001}},
    ]
    small = ["size/S"]
    assert run_script(step, cases) == [
        small, small, small, small, ["ai", *small], ["ai", "testing", *small],
        ["ai", "testing", *small], ["-ai", *small], small, [],
    ]


def test_stale_preview_link_scope_and_late_activity():
    wf = workflow("stale.yml")
    job = wf["jobs"]["stale"]
    assert wf["on"]["workflow_dispatch"]["inputs"]["apply_changes"]["default"] == "false"
    assert "github.event_name == 'schedule' || inputs.apply_changes == true" in job["env"]["STALE_WRITE"]
    assert "env.STALE_WRITE != 'true'" in job["steps"][0]["with"]["debug-only"]
    live = {"write": "true"}
    cases = [
        {}, {"write": "false", "issue": {"labels": []}},
        {**live, "ref": "Refs #20, #42"}, {**live, "ref": "org/project#42"},
        {**live, "lateRef": "https://github.com/ORG/project/issues/42"},
        {**live, "reply": True}, {**live, "issue": {"labels": ["stale", "bug"]}},
        {**live, "events": [{"event": "cross-referenced", "created_at": "2020-02-02"}]},
        {**live, "ref": "other/project#42"}, live, {**live, "issue": {"labels": []}},
    ]
    close = ["closed", "comment"]
    assert run_script(job["steps"][1], cases) == [
        [], [], *[["-stale"]] * 6, close, close, ["comment", "stale"],
    ]


def test_native_pins_and_paginated_closing_references():
    step = workflow("stale.yml")["jobs"]["stale"]["steps"][1]
    live = {"write": "true"}
    cases = [
        {**live, "pinned": True, "issue": {"labels": []}},
        {**live, "pinned": True},
        {**live, "latePin": True},  # pinned while the close was being checked
        {**live, "nextRepo": "ORG/Project"},
        {**live, "nextRepo": "other/project"},
        {"pinned": True},  # preview cannot remove the label
    ]
    assert run_script(step, cases) == [
        [], ["-stale"], ["-stale"], ["-stale"], ["closed", "comment"], [],
    ]


def test_nullable_closing_links_still_protect_text_and_continue_scanning():
    step = workflow("stale.yml")["jobs"]["stale"]["steps"][1]
    local = {"number": 42, "repository": {"nameWithOwner": "ORG/project"}}
    page = {"pageInfo": {"hasNextPage": False}}
    cases = [
        {"refs": None, "ref": "Refs #42"},
        {"refs": None, "lateRef": "Refs #42"},  # ref added during the final check
        {"refs": {**page, "nodes": [None, local]}},
        {"refs": {**page, "nodes": None}, "ref": "Refs #42"},
        {"nextRepo": "other/project", "nextRefs": None, "ref": "Refs #42"},
        {"refs": None, "extraPRs": [None, {"number": 2, "title": "Refs #42"}]},
        {"refs": None, "ref": "other/project#42"},
        {"refs": None, "issue": {"labels": []}},
    ]
    assert run_script(step, [{"write": "true", **case} for case in cases]) == [
        *[["-stale"]] * 6, ["closed", "comment"], ["comment", "stale"],
    ]


def test_nullable_outer_nodes_keep_other_exemptions_on_both_scans():
    step = workflow("stale.yml")["jobs"]["stale"]["steps"][1]
    cases = [
        {"initialNull": "pins", "ref": "Refs #42"},
        {"initialNull": "prs", "pinned": True},
        {"lateNull": "pins", "lateRef": "Refs #42"},
        {"lateNull": "prs", "latePin": True},
        {"initialNull": "prs", "issue": {"labels": ["stale", "bug"]}},
    ]
    assert run_script(step, [{"write": "true", **case} for case in cases]) == [["-stale"]] * len(cases)


def test_pr_step_leaves_issue_cleanup_to_the_issue_step():
    pr_step, issue_step = workflow("stale.yml")["jobs"]["stale"]["steps"]
    options = pr_step["with"]
    assert options["days-before-issue-stale"] == options["days-before-issue-close"] == "-1"
    assert options["remove-issue-stale-when-updated"] == "false"
    assert options["remove-pr-stale-when-updated"] == "true"
    assert "stale" in options["exempt-issue-labels"].split(",")
    assert "stale" not in options["exempt-pr-labels"].split(",")
    # After the PR-only step an old stale Issue is still tagged, even when
    # updated_at advanced after an unrelated bot label. Only body edits count here.
    tagged = {"write": "true", "issue": {"labels": ["stale", "triaged"], "updated_at": "2020-02-02"}}
    cases = [
        {**tagged, "lastEditedAt": "2020-02-02"},
        {**tagged, "lateEdit": True},  # arrives as the open PR list is refreshed
        {**tagged, "lastEditedAt": "2020-01-31"},
        tagged,
        {**tagged, "write": "false", "lateEdit": True},
    ]
    assert run_script(issue_step, cases) == [
        ["-stale"], ["-stale"], ["closed", "comment"], ["closed", "comment"], [],
    ]
