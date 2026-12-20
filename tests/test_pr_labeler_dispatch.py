"""Exercise manual PR labeling offline with the workflow's actual GitHub Script."""

import json
import shutil
import subprocess

import pytest

from tests.test_issue_pr_automation import workflow


def run_dispatches(*cases, job="labeler"):
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    step = workflow("pr-labeler.yml")["jobs"][job]["steps"][0]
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
      let getCalls = 0;
      const pulls = {
        get: endpoint('get', () => {
          const override = Array.isArray(c.prSequence)
            ? c.prSequence[Math.min(getCalls, c.prSequence.length - 1)]
            : c.pr;
          getCalls += 1;
          return {data: {state:'open', changed_files:1, head:{sha:'aaa'}, base:{ref:'main'}, ...override}};
        }),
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


def _eval_concurrency_expr(template, github_ctx, inputs_ctx, needs_ctx):
    """Evaluate the workflow's actual concurrency expression strings via Node.js."""
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    harness = """
    const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
    const { template, github, inputs, needs } = payload;
    const rendered = template.replace(/\\$\\{\\{([\\s\\S]*?)\\}\\}/g, (_, expr) => {
      const fn = new Function('github', 'inputs', 'needs', `return (${expr});`);
      const val = fn(github, inputs, needs);
      return val === null || val === undefined ? '' : String(val);
    });
    console.log(JSON.stringify(rendered.trim()));
    """
    result = subprocess.run(
        [node, "-e", harness],
        input=json.dumps({
            "template": template,
            "github": github_ctx,
            "inputs": inputs_ctx,
            "needs": needs_ctx,
        }),
        encoding="utf-8",
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_dispatch_is_opt_in_and_manual_runs_cannot_cancel_or_replace_auto_labeler():
    wf = workflow("pr-labeler.yml")
    inputs = wf["on"]["workflow_dispatch"]["inputs"]
    assert inputs["pr_number"]["required"] == "true"
    assert inputs["apply_changes"]["type"] == "boolean"
    assert inputs["apply_changes"]["default"] == "false"
    job = wf["jobs"]["labeler"]
    group_expr = job["concurrency"]["group"]
    cancel_expr = job["concurrency"]["cancel-in-progress"]
    assert "github.event_name == 'workflow_dispatch'" in group_expr
    assert "inputs.apply_changes == true && 'manual-' || 'preview-'" in group_expr
    assert "github.event.pull_request.number || (needs.validate_dispatch.result == 'success' && inputs.pr_number)" in group_expr
    assert "github.event_name != 'workflow_dispatch' || inputs.apply_changes != true" in cancel_expr

    auto_group = _eval_concurrency_expr(
        group_expr,
        {"event_name": "pull_request_target", "event": {"pull_request": {"number": 42}}},
        {},
        {"validate_dispatch": {"result": "skipped"}},
    )
    auto_cancel = _eval_concurrency_expr(
        cancel_expr,
        {"event_name": "pull_request_target", "event": {"pull_request": {"number": 42}}},
        {},
        {"validate_dispatch": {"result": "skipped"}},
    )
    preview_group = _eval_concurrency_expr(
        group_expr,
        {"event_name": "workflow_dispatch", "event": {"pull_request": {}}},
        {"pr_number": "42", "apply_changes": False},
        {"validate_dispatch": {"result": "success"}},
    )
    preview_cancel = _eval_concurrency_expr(
        cancel_expr,
        {"event_name": "workflow_dispatch", "event": {"pull_request": {}}},
        {"pr_number": "42", "apply_changes": False},
        {"validate_dispatch": {"result": "success"}},
    )
    manual_apply_group = _eval_concurrency_expr(
        group_expr,
        {"event_name": "workflow_dispatch", "event": {"pull_request": {}}},
        {"pr_number": "42", "apply_changes": True},
        {"validate_dispatch": {"result": "success"}},
    )
    manual_apply_cancel = _eval_concurrency_expr(
        cancel_expr,
        {"event_name": "workflow_dispatch", "event": {"pull_request": {}}},
        {"pr_number": "42", "apply_changes": True},
        {"validate_dispatch": {"result": "success"}},
    )
    rejected_group = _eval_concurrency_expr(
        group_expr,
        {"event_name": "workflow_dispatch", "event": {"pull_request": {}}},
        {"pr_number": "42", "apply_changes": True},
        {"validate_dispatch": {"result": "failure"}},
    )

    assert (auto_group, auto_cancel) == ("pr-labeler-42", "true")
    assert (preview_group, preview_cancel) == ("pr-labeler-preview-42", "true")
    assert (manual_apply_group, manual_apply_cancel) == ("pr-labeler-manual-42", "false")
    assert rejected_group == "pr-labeler-manual-rejected"
    # Manual preview, manual apply, and rejected dispatches are strictly disjoint
    # from the automatic pull_request_target group, so they can never cancel a
    # running OR replace a pending automatic label update (even if the PR merges).
    assert auto_group not in {preview_group, manual_apply_group, rejected_group}
    assert preview_group != manual_apply_group
    assert [s["uses"] for s in job["steps"]] == ["actions/github-script@v8"]
    assert "${{" not in job["steps"][0]["with"]["script"]


def test_manual_validation_precedes_the_cancelable_group_and_skips_automatic_events():
    jobs = workflow("pr-labeler.yml")["jobs"]
    check = jobs["validate_dispatch"]
    assert check["if"] == "github.event_name == 'workflow_dispatch'"
    assert check["permissions"] == {} and "concurrency" not in check
    assert [s["uses"] for s in check["steps"]] == ["actions/github-script@v8"]
    assert "${{" not in check["steps"][0]["with"]["script"]
    labeler = jobs["labeler"]
    assert labeler["needs"] == "validate_dispatch"
    condition = " ".join(labeler["if"].split())
    assert "!cancelled()" in condition
    assert "(github.event_name == 'pull_request_target' || needs.validate_dispatch.result == 'success')" in condition
    live = {"apply_changes": "true"}
    accepted, *rejected = run_dispatches(
        {"inputs": live},
        *({"inputs": live, "ref": ref} for ref in ("refs/heads/other", "refs/heads/Trunk", "refs/tags/trunk")),
        {"inputs": {**live, "pr_number": "42,43"}},
        job="validate_dispatch",
    )
    assert accepted == {"reads": [], "writes": [], "preview": ""}
    assert all(r["error"] and not r["reads"] and not r["writes"] for r in rejected)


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


def test_manual_apply_aborts_before_writes_if_pr_merges_or_changes_mid_run():
    live = {"apply_changes": "true"}
    merged_mid_run, head_changed, base_changed = run_dispatches(
        {"inputs": live, "prSequence": [{"state": "open"}, {"state": "closed"}]},
        {"inputs": live, "prSequence": [{"head": {"sha": "aaa"}}, {"head": {"sha": "bbb"}}]},
        {"inputs": live, "prSequence": [{"base": {"ref": "main"}}, {"base": {"ref": "release"}}]},
    )
    assert "not open" in merged_mid_run["error"] and not merged_mid_run["writes"]
    assert "changed while applying labels" in head_changed["error"] and not head_changed["writes"]
    assert "changed while applying labels" in base_changed["error"] and not base_changed["writes"]


def test_manual_apply_reconciles_when_push_and_auto_labeler_finish_mid_write():
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    step = workflow("pr-labeler.yml")["jobs"]["labeler"]["steps"][0]
    harness = """
    const run = async (github, context, core, console) => {
    """ + step["with"]["script"] + """
    };
    (async () => {
      // Shared stateful PR store reproducing the exact interleaving:
      // 1) Manual apply reads head="a" (tests/a.py, size/S) while PR currently has documentation, size/M.
      // 2) Manual apply passes pre-write pulls.get while still on head="a".
      // 3) Right before manual apply's first removeLabel hits GitHub, a push advances to head="b"
      //    (docs/a.md, 60 additions -> documentation, size/M), auto pull_request_target finishes,
      //    and the PR merges (state="closed").
      // 4) Manual apply executes its stale head="a" writes, then detects head="a" -> head="b"
      //    and reconciles the PR back to documentation, size/M.
      const state = {
        pr: { state: 'open', changed_files: 1, additions: 10, deletions: 0, head: { sha: 'a' }, base: { ref: 'main' } },
        files: [{ filename: 'tests/a.py', additions: 10, deletions: 0 }],
        labels: new Set(['documentation', 'size/M']),
        events: [
          { event: 'labeled', label: { name: 'documentation' }, created_at: '2026-01-01T00:00:00Z',
            actor: { type: 'Bot', login: 'github-actions[bot]' } },
        ],
        interleaved: false,
        tick: 1,
      };
      const errors = [];
      const core = { setFailed(msg) { errors.push(msg); }, info() {}, summary: { addHeading() { return this; }, addCodeBlock() { return this; }, write() {} } };
      const github = {
        paginate: (fn, opts) => fn(opts),
        rest: {
          pulls: {
            get: async () => ({ data: JSON.parse(JSON.stringify(state.pr)) }),
            listFiles: async () => JSON.parse(JSON.stringify(state.files)),
          },
          issues: {
            listLabelsOnIssue: async () => Array.from(state.labels),
            listEvents: async () => JSON.parse(JSON.stringify(state.events)),
            removeLabel: async ({ name }) => {
              if (!state.interleaved) {
                state.interleaved = true;
                // Push head="b" + auto pull_request_target completion + merge right before stale write.
                state.pr = { state: 'closed', changed_files: 1, additions: 60, deletions: 0, head: { sha: 'b' }, base: { ref: 'main' } };
                state.files = [{ filename: 'docs/a.md', additions: 60, deletions: 0 }];
                state.labels = new Set(['documentation', 'size/M']);
              }
              if (!state.labels.has(name)) {
                const err = new Error('Not Found');
                err.status = 404;
                throw err;
              }
              state.labels.delete(name);
            },
            addLabels: async ({ labels }) => {
              for (const name of labels) {
                state.labels.add(name);
                state.tick += 1;
                state.events.push({
                  event: 'labeled',
                  label: { name },
                  created_at: `2026-01-01T00:00:${String(state.tick).padStart(2, '0')}Z`,
                  actor: { type: 'Bot', login: 'github-actions[bot]' },
                });
              }
            },
          },
        },
      };
      const context = {
        repo: { owner: 'org', repo: 'project' },
        eventName: 'workflow_dispatch',
        ref: 'refs/heads/main',
        payload: {
          repository: { default_branch: 'main' },
          inputs: { pr_number: '42', apply_changes: 'true' },
        },
      };
      await run(github, context, core, { log() {} });
      console.log(JSON.stringify({ labels: Array.from(state.labels).sort(), errors }));
    })();
    """
    result = subprocess.run([node, "-e", harness], encoding="utf-8", capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"labels": ["documentation", "size/M"], "errors": []}
