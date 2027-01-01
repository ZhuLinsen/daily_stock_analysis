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
      const baseIssue = {state:'open', number:42, labels:['stale'], updated_at:'2020-01-01'};
      const issueList = c.issues
        ? c.issues.map(item => ({...baseIssue, ...item}))
        : [{...baseIssue, ...c.issue}];
      const issueByNum = new Map(issueList.map(item => [item.number, item]));
      const tag = (num, op) => (c.issues ? `${num}:${op}` : op);
      const stamp = '2020-02-01T00:00:00Z';
      const events = [{event:'labeled', label:{name:'stale'}, created_at:stamp}, ...(c.events || [])];
      const issues = {
        get: async ({issue_number}) => ({data:issueByNum.get(issue_number) || issueList[0]}),
        listForRepo: () => issueList,
        listLabelsOnIssue: () => c.labels || [],
        listEvents: () => c.events || [],
        listEventsForTimeline: () => events,
        listComments: ({since}) => c.reply && Date.parse(since)<Date.parse(stamp)
          ? [{user:{type:'User'},created_at:stamp}] : [],
        removeLabel: ({issue_number, name}) => writes.push(tag(issue_number, '-'+name)),
        addLabels: ({issue_number, labels}) => writes.push(...labels.map(l => tag(issue_number, l))),
        update: ({issue_number, state}) => writes.push(tag(issue_number, state)),
        createComment: ({issue_number}) => writes.push(tag(issue_number, 'comment')),
      };
      const pulls = {listFiles: () => [{filename:c.path, additions:1}]};
      let scans = 0;
      const github = {
        rest:{issues,pulls}, paginate:(fn,opts) => fn(opts),
        graphql: (query, vars) => {
          if (query.includes('lastEditedAt') && issueByNum.has(vars.number)) {
            if (c.editNull === 'repository') return {repository:null};
            if (c.editNull === 'issue') return {repository:{issue:null}};
            const lastEditedAt = scans > 1 && c.lateEdit ? stamp : c.lastEditedAt ?? null;
            return {repository:{issue:{lastEditedAt}}};
          }
          if (query.includes('isPinned') && issueByNum.has(vars.number)) {
            if (c.pinCheckNull === 'repository') return {repository:null};
            if (c.pinCheckNull === 'issue') return {repository:{issue:null}};
            if (c.pinCheckNull === 'value') return {repository:{issue:{isPinned:null}}};
            const truePinned = Array.isArray(c.pinned)
              ? c.pinned
              : (c.pinned || (scans > 1 && c.latePin) ? [42] : []);
            return {repository:{issue:{isPinned:truePinned.includes(vars.number)}}};
          }
          const pageInfo = {hasNextPage:false};
          if (vars.after === 'first-page' && vars.number === 1 && query.includes('closingIssuesReferences')) {
            if (c.nextNull === 'repository') return {repository:null};
            if (c.nextNull === 'pullRequest') return {repository:{pullRequest:null}};
            const repoName = scans > 1 ? (c.lateNextRepo || c.nextRepo) : c.nextRepo;
            const nodes = [{number:42,repository:{nameWithOwner:repoName}}];
            const refs = 'nextRefs' in c ? c.nextRefs : {pageInfo,nodes};
            return {repository:{pullRequest:{closingIssuesReferences:refs}}};
          }
          scans++;
          const pinNumbers = Array.isArray(c.pinned)
            ? c.pinned
            : (c.pinned || (scans > 1 && c.latePin) ? [42] : []);
          const nodes = pinNumbers.map(number => ({issue:{number}}));
          const pageRepo = scans > 1 ? (c.lateNextRepo || c.nextRepo) : c.nextRepo;
          const refs = 'refs' in c ? c.refs : {
            nodes:[], pageInfo:pageRepo ? {hasNextPage:true,endCursor:'first-page'} : pageInfo,
          };
          const pr = {number:1,body:scans > 1 ? c.lateRef : c.ref,closingIssuesReferences:refs};
          const missing = scans > 1 ? c.lateNull : c.initialNull;
          if (missing === 'repository') return {repository:null};
          const pinnedIssues = missing === 'pinnedIssues'
            ? null
            : {pageInfo:c.pinnedPageInfo || pageInfo, nodes:missing === 'pins' ? null : nodes};
          const pullRequests = missing === 'pullRequests'
            ? null
            : {pageInfo:c.prPageInfo || pageInfo, nodes:missing === 'prs' ? null : [pr,...(c.extraPRs || [])]};
          return {repository:{pinnedIssues, pullRequests}};
        },
      };
      const context = {repo:{owner:'org',repo:'project'},payload:{pull_request:{number:1,...c.pr}}};
      if (c.captureError) {
        try {
          await run(github, context, {env:{STALE_WRITE:c.write}}, {log() {}});
          return {writes, error: null};
        } catch (err) {
          return {writes, error: err.message};
        }
      }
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
        ["ai", "testing", *small], [*small, "-ai"], small, [],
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
        {"initialNull": "pinnedIssues", "ref": "Refs #42"},
        {"lateNull": "pinnedIssues", "lateRef": "Refs #42"},
        {"initialNull": "pinnedIssues", "nextRepo": "ORG/Project"},
        {"lateNull": "pinnedIssues", "lateNextRepo": "ORG/Project"},
        {"initialNull": "pullRequests", "pinned": True},
        {"lateNull": "pullRequests", "latePin": True},
        {"nextRepo": "other/project", "nextNull": "pullRequest", "ref": "Refs #42"},
    ]
    assert run_script(step, [{"write": "true", **case} for case in cases]) == [["-stale"]] * len(cases)


def test_preclose_refresh_preserves_confirmed_protection_across_issues():
    step = workflow("stale.yml")["jobs"]["stale"]["steps"][1]
    two_stale = [{"number": 42, "labels": ["stale"]}, {"number": 43, "labels": ["stale"]}]
    stale_and_idle = [{"number": 42, "labels": ["stale"]}, {"number": 43, "labels": []}]
    cases = [
        {"issues": two_stale, "pinned": [43], "lateNull": "pinnedIssues"},
        {"issues": two_stale, "pinned": [43], "lateNull": "pins"},
        {"issues": stale_and_idle, "pinned": [43], "lateNull": "pinnedIssues"},
        {"issues": two_stale, "ref": "Refs #43", "lateNull": "prs"},
        {"issues": two_stale, "ref": "Refs #43", "lateNull": "pullRequests"},
    ]
    assert run_script(step, [{"write": "true", **case} for case in cases]) == [
        ["42:closed", "42:comment", "43:-stale"],
        ["42:closed", "42:comment", "43:-stale"],
        ["42:closed", "42:comment"],
        ["42:closed", "42:comment", "43:-stale"],
        ["42:closed", "42:comment", "43:-stale"],
    ]


def test_nullable_pinned_issues_verifies_issue_is_pinned_and_fails_safely_on_incomplete_pages():
    step = workflow("stale.yml")["jobs"]["stale"]["steps"][1]
    # When pinnedIssues is null/incomplete, per-issue Issue.isPinned still allows
    # confirmed unpinned issues to be marked stale/closed while protecting pinned
    # issues (even when pinned before the stale label on both scans).
    verified_cases = [
        {"initialNull": "pinnedIssues", "issue": {"labels": []}},
        {"initialNull": "pinnedIssues"},
        {"lateNull": "pinnedIssues"},
        {
            "initialNull": "pinnedIssues",
            "lateNull": "pinnedIssues",
            "pinned": [42],
            "events": [{"event": "pinned", "created_at": "2020-01-15T00:00:00Z"}],
        },
        {
            "initialNull": "pins",
            "lateNull": "pins",
            "pinned": [42],
            "events": [{"event": "pinned", "created_at": "2020-01-15T00:00:00Z"}],
        },
        {"initialNull": "pinnedIssues", "pinned": [42], "issue": {"labels": []}},
        {"lateNull": "pinnedIssues", "latePin": True},
    ]
    assert run_script(step, [{"write": "true", **case} for case in verified_cases]) == [
        ["comment", "stale"],
        ["closed", "comment"],
        ["closed", "comment"],
        ["-stale"],
        ["-stale"],
        [],
        ["-stale"],
    ]
    error_cases = [
        {"captureError": True, "initialNull": "repository"},
        {"captureError": True, "lateNull": "repository"},
        {"captureError": True, "nextRepo": "ORG/Project", "nextNull": "repository"},
        {"captureError": True, "pinnedPageInfo": {"hasNextPage": True}},
        {"captureError": True, "prPageInfo": {"hasNextPage": True, "endCursor": None}},
        {"captureError": True, "prPageInfo": {"hasNextPage": True, "endCursor": "same-pr-cursor"}},
        {
            "captureError": True,
            "refs": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}},
        },
        {
            "captureError": True,
            "nextRepo": "other/project",
            "nextRefs": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "first-page"}},
        },
        {"captureError": True, "editNull": "repository"},
        {"captureError": True, "editNull": "issue"},
        {"captureError": True, "initialNull": "pinnedIssues", "pinCheckNull": "repository"},
        {"captureError": True, "initialNull": "pinnedIssues", "pinCheckNull": "issue"},
        {"captureError": True, "initialNull": "pinnedIssues", "pinCheckNull": "value"},
        {
            "captureError": True,
            "initialNull": "pinnedIssues",
            "pinCheckNull": "issue",
            "issue": {"labels": []},
        },
        {"captureError": True, "lateNull": "pinnedIssues", "pinCheckNull": "issue"},
    ]
    results = run_script(step, [{"write": "true", **case} for case in error_cases])
    assert all(r["writes"] == [] and r["error"] for r in results)
    assert "repository protection data" in results[0]["error"]
    assert "repository protection data" in results[1]["error"]
    assert "repository protection data" in results[2]["error"]
    assert "Incomplete pinned issue list" in results[3]["error"]
    assert "Incomplete open pull request list" in results[4]["error"]
    assert "Incomplete open pull request list" in results[5]["error"]
    assert "Incomplete closing issue references list" in results[6]["error"]
    assert "Incomplete closing issue references list" in results[7]["error"]
    assert "Cannot verify Issue body edit time" in results[8]["error"]
    assert "Cannot verify Issue body edit time" in results[9]["error"]
    assert "Cannot verify Issue pin status" in results[10]["error"]
    assert "Cannot verify Issue pin status" in results[11]["error"]
    assert "Cannot verify Issue pin status" in results[12]["error"]
    assert "Cannot verify Issue pin status" in results[13]["error"]
    assert "Cannot verify Issue pin status" in results[14]["error"]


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
