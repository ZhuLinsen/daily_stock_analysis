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
        graphql: () => ({repository:{pullRequests:{pageInfo:{hasNextPage:false},
          nodes:[{body:++scans > 1 ? c.lateRef : c.ref}]}}}),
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
    step = workflow("pr-labeler.yml")["jobs"]["labeler"]["steps"][0]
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
