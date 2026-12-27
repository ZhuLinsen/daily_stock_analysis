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
    assert "github.event_name == 'workflow_dispatch' && needs.validate_dispatch.result == 'success' && (inputs.apply_changes == true && 'manual-' || 'preview-') || ''" in group_expr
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
    assert rejected_group == "pr-labeler-rejected"
    # Preview, validated manual apply, and rejected dispatches all stay strictly
    # outside pr-labeler-<pr> so manual runs can never cancel a running automatic
    # job or replace a pending one (GitHub replaces pending jobs in the same group
    # even when cancel-in-progress is false).
    assert auto_group not in {preview_group, manual_apply_group, rejected_group}
    assert preview_group != manual_apply_group
    assert job["steps"][0]["with"]["retries"] == "3"
    assert [s["uses"] for s in job["steps"]] == ["actions/github-script@v8"]
    assert "${{" not in job["steps"][0]["with"]["script"]

    # Simulate GitHub Actions concurrency queue semantics (at most 1 running + 1
    # pending job per group; enqueueing into the same group replaces any pending job):
    # Auto A is running, Auto B is pending, and validated Manual Apply enqueues.
    # Auto B must NOT be cancelled/replaced, and even if pulls.get returns 503 for
    # Manual Apply after PR merges, Auto B still runs from its event payload and
    # listFiles to update labels to ['documentation', 'size/M'].
    groups = {}

    def enqueue(group, cancel_in_progress, job_id):
        slot = groups.setdefault(group, {"running": None, "pending": None, "cancelled": []})
        if slot["pending"] is not None:
            slot["cancelled"].append(slot["pending"])
        if slot["running"] is None:
            slot["running"] = job_id
        elif cancel_in_progress == "true":
            slot["cancelled"].append(slot["running"])
            slot["running"] = job_id
            slot["pending"] = None
        else:
            slot["pending"] = job_id

    enqueue(auto_group, auto_cancel, "auto-A")
    # Auto B arrives while Auto A is exiting; simulate Auto B queued as pending.
    groups[auto_group]["pending"] = "auto-B"
    enqueue(manual_apply_group, manual_apply_cancel, "manual-apply")
    assert groups[auto_group]["pending"] == "auto-B"
    assert "auto-B" not in groups[auto_group]["cancelled"]

    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    step = job["steps"][0]
    harness = """
    process.env.PR_LABELER_RETRY_DELAY_MS = '0';
    process.env.DISPATCH_VALIDATED_OPEN = 'true';
    const run = async (github, context, core, console) => {
    """ + step["with"]["script"] + """
    };
    (async () => {
      const labels = new Set(['testing', 'size/S']);
      const events = [{
        event: 'labeled',
        label: { name: 'testing' },
        created_at: '2026-01-01T00:00:00Z',
        actor: { type: 'Bot', login: 'github-actions[bot]' },
      }];
      const files = [{ filename: 'docs/guide.md', additions: 80, deletions: 0 }];
      const github = {
        paginate: (fn, opts) => fn(opts),
        rest: {
          pulls: {
            get: async () => {
              const err = new Error('Service Unavailable');
              err.status = 503;
              throw err;
            },
            listFiles: async () => files,
          },
          issues: {
            listLabelsOnIssue: async () => Array.from(labels),
            listEvents: async () => events,
            addLabels: async ({ labels: added }) => { for (const l of added) labels.add(l); },
            removeLabel: async ({ name }) => { labels.delete(name); },
          },
        },
      };
      const manualErrors = [];
      const autoErrors = [];
      const mkCore = (errs) => ({
        setFailed(msg) { errs.push(msg); },
        info() {},
        summary: { addHeading() { return this; }, addCodeBlock() { return this; }, write() {} },
      });
      // Manual apply fails on pulls.get 503 without touching labels.
      let manualThrew = false;
      try {
        await run(github, {
          repo: { owner: 'org', repo: 'project' },
          eventName: 'workflow_dispatch',
          ref: 'refs/heads/main',
          payload: { repository: { default_branch: 'main' }, inputs: { pr_number: '42', apply_changes: 'true' } },
        }, mkCore(manualErrors), { log() {} });
      } catch (_) {
        manualThrew = true;
      }
      // Pending Auto B survives because manual apply ran in pr-labeler-manual-42,
      // and updates labels using its event payload + listFiles without pulls.get.
      await run(github, {
        repo: { owner: 'org', repo: 'project' },
        eventName: 'pull_request_target',
        payload: {
          pull_request: { number: 42, changed_files: 1, additions: 80, deletions: 0, head: { sha: 'b' }, base: { ref: 'main' } },
        },
      }, mkCore(autoErrors), { log() {} });
      console.log(JSON.stringify({ manualThrew, autoErrors, labels: Array.from(labels).sort() }));
    })();
    """
    sim = subprocess.run([node, "-e", harness], encoding="utf-8", capture_output=True, timeout=15)
    assert sim.returncode == 0, sim.stderr
    assert json.loads(sim.stdout) == {
        "manualThrew": True,
        "autoErrors": [],
        "labels": ["documentation", "size/M"],
    }


def test_manual_validation_precedes_the_cancelable_group_and_skips_automatic_events():
    jobs = workflow("pr-labeler.yml")["jobs"]
    check = jobs["validate_dispatch"]
    assert check["if"] == "github.event_name == 'workflow_dispatch'"
    assert check["permissions"] == {"pull-requests": "read"} and "concurrency" not in check
    assert check["steps"][0]["with"]["retries"] == "3"
    assert [s["uses"] for s in check["steps"]] == ["actions/github-script@v8"]
    assert "${{" not in check["steps"][0]["with"]["script"]
    labeler = jobs["labeler"]
    assert labeler["needs"] == "validate_dispatch"
    condition = " ".join(labeler["if"].split())
    assert "!cancelled()" in condition
    assert "(github.event_name == 'pull_request_target' || needs.validate_dispatch.result == 'success')" in condition
    live = {"apply_changes": "true"}
    accepted, closed_pr, *rejected = run_dispatches(
        {"inputs": live},
        {"inputs": live, "pr": {"state": "closed", "merged": True}},
        *({"inputs": live, "ref": ref} for ref in ("refs/heads/other", "refs/heads/Trunk", "refs/tags/trunk")),
        {"inputs": {**live, "pr_number": "42,43"}},
        job="validate_dispatch",
    )
    assert accepted == {"reads": ["get"], "writes": [], "preview": ""}
    assert "not open" in closed_pr["error"] and closed_pr["reads"] == ["get"] and not closed_pr["writes"]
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
    assert applied["writes"] == ["documentation", "size/S", "-size/M", "-AI"]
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


def test_or_cor_2a9d4f31_add_before_remove_503_multi_revision_and_mid_queue_merge():
    """Regression for OR-COR-2a9d4f31 & OR-COR-7864af12:
    1) Single push A->B + 503 on addLabels (both transient 503 and permanent 503)
       never strips labels down to an empty set; transient 503 recovers to
       ['documentation', 'size/M'] and permanent 503 preserves ['documentation', 'size/M']
       while failing closed.
    2) Multi-revision A -> B -> C -> D progression converges cleanly to D's
       ['documentation', 'size/M'] instead of exiting after 2 passes with stale labels.
    3) Open PR validated by validate_dispatch (DISPATCH_VALIDATED_OPEN=true) that
       merges while queued in pr-labeler-<pr> reconciles the merged PR's final labels."""
    node = shutil.which("node")
    if not node:
        pytest.skip("GitHub Script tests require Node.js")
    step = workflow("pr-labeler.yml")["jobs"]["labeler"]["steps"][0]
    harness = """
    process.env.PR_LABELER_RETRY_DELAY_MS = '0';
    const run = async (github, context, core, console) => {
    """ + step["with"]["script"] + """
    };
    const manualContext = {
      repo: { owner: 'org', repo: 'project' },
      eventName: 'workflow_dispatch',
      ref: 'refs/heads/main',
      payload: {
        repository: { default_branch: 'main' },
        inputs: { pr_number: '42', apply_changes: 'true' },
      },
    };
    const mkCore = (errors) => ({
      setFailed(msg) { errors.push(msg); },
      info() {},
      summary: { addHeading() { return this; }, addCodeBlock() { return this; }, write() {} },
    });

    async function scenarioPermanent503() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const state = {
        pr: { state: 'open', changed_files: 1, additions: 10, deletions: 0, head: { sha: 'a' }, base: { ref: 'main' } },
        files: [{ filename: 'tests/a.py', additions: 10, deletions: 0 }],
        labels: new Set(['documentation', 'size/M']),
        events: [{ event: 'labeled', label: { name: 'documentation' }, created_at: '2026-01-01T00:00:00Z',
                   actor: { type: 'Bot', login: 'github-actions[bot]' } }],
        advanced: false,
      };
      const errors = [];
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
            addLabels: async () => {
              if (!state.advanced) {
                state.advanced = true;
                state.pr = { state: 'closed', merged: true, changed_files: 1, additions: 60, deletions: 0, head: { sha: 'b' }, base: { ref: 'main' } };
                state.files = [{ filename: 'docs/a.md', additions: 60, deletions: 0 }];
                state.labels = new Set(['documentation', 'size/M']);
              }
              const err = new Error('Service Unavailable');
              err.status = 503;
              throw err;
            },
            removeLabel: async ({ name }) => { state.labels.delete(name); },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return { labels: Array.from(state.labels).sort(), failed: errors.length > 0 };
    }

    async function scenarioFourRevisionsABCD() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const revisions = [
        { sha: 'b', file: 'src/config.py', add: 10, autoLabels: ['configuration', 'size/S'] },
        { sha: 'c', file: 'tests/b.py', add: 10, autoLabels: ['testing', 'size/S'] },
        { sha: 'd', file: 'docs/final.md', add: 80, autoLabels: ['documentation', 'size/M'], closed: true },
      ];
      let revIdx = 0;
      const state = {
        pr: { state: 'open', changed_files: 1, additions: 10, deletions: 0, head: { sha: 'a' }, base: { ref: 'main' } },
        files: [{ filename: 'tests/a.py', additions: 10, deletions: 0 }],
        labels: new Set(['ai', 'size/L']),
        events: [
          { event: 'labeled', label: { name: 'ai' }, created_at: '2026-01-01T00:00:00Z', actor: { type: 'Bot', login: 'github-actions[bot]' } },
        ],
        tick: 1,
      };
      const recordBotLabels = (names) => {
        for (const name of names) {
          state.tick += 1;
          state.events.push({
            event: 'labeled',
            label: { name },
            created_at: `2026-01-01T00:00:${String(state.tick).padStart(2, '0')}Z`,
            actor: { type: 'Bot', login: 'github-actions[bot]' },
          });
        }
      };
      const advanceRevision = () => {
        if (revIdx < revisions.length) {
          const next = revisions[revIdx];
          revIdx += 1;
          state.pr = {
            state: next.closed ? 'closed' : 'open',
            merged: Boolean(next.closed),
            changed_files: 1,
            additions: next.add,
            deletions: 0,
            head: { sha: next.sha },
            base: { ref: 'main' },
          };
          state.files = [{ filename: next.file, additions: next.add, deletions: 0 }];
          state.labels = new Set(next.autoLabels);
          recordBotLabels(next.autoLabels);
        }
      };
      const errors = [];
      let lastAdvancedFromSha = null;
      const maybeAdvanceOncePerPass = () => {
        if (lastAdvancedFromSha !== state.pr.head.sha) {
          lastAdvancedFromSha = state.pr.head.sha;
          advanceRevision();
        }
      };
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
            addLabels: async ({ labels }) => {
              maybeAdvanceOncePerPass();
              for (const name of labels) {
                state.labels.add(name);
              }
              recordBotLabels(labels);
            },
            removeLabel: async ({ name }) => {
              maybeAdvanceOncePerPass();
              if (!state.labels.has(name)) {
                const err = new Error('Not Found');
                err.status = 404;
                throw err;
              }
              state.labels.delete(name);
            },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return { labels: Array.from(state.labels).sort(), errors };
    }

    async function scenarioMergedWhileQueuedAfterValidation() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const state = {
        pr: { state: 'closed', merged: true, changed_files: 1, additions: 75, deletions: 0, head: { sha: 'final' }, base: { ref: 'main' } },
        files: [{ filename: 'docs/release.md', additions: 75, deletions: 0 }],
        labels: new Set(['testing', 'size/S']),
        events: [{ event: 'labeled', label: { name: 'testing' }, created_at: '2026-01-01T00:00:00Z',
                   actor: { type: 'Bot', login: 'github-actions[bot]' } }],
      };
      const errors = [];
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
            addLabels: async ({ labels }) => { for (const l of labels) state.labels.add(l); },
            removeLabel: async ({ name }) => { state.labels.delete(name); },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return { labels: Array.from(state.labels).sort(), errors };
    }

    async function scenarioRecoveryAdvancesBToC() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const state = {
        pr: { state: 'open', changed_files: 1, additions: 10, deletions: 0, head: { sha: 'a' }, base: { ref: 'main' } },
        files: [{ filename: 'tests/a.py', additions: 10, deletions: 0 }],
        labels: new Set(['ai', 'size/L']),
        events: [
          { event: 'labeled', label: { name: 'ai' }, created_at: '2026-01-01T00:00:00Z', actor: { type: 'Bot', login: 'github-actions[bot]' } },
        ],
        tick: 1,
        failAttemptsLeft: 3,
        advancedToC: false,
      };
      const recordBot = (names) => {
        for (const name of names) {
          state.tick += 1;
          state.events.push({
            event: 'labeled',
            label: { name },
            created_at: `2026-01-01T00:00:${String(state.tick).padStart(2, '0')}Z`,
            actor: { type: 'Bot', login: 'github-actions[bot]' },
          });
        }
      };
      const errors = [];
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
            addLabels: async ({ labels }) => {
              if (state.failAttemptsLeft > 0) {
                state.failAttemptsLeft -= 1;
                if (state.pr.head.sha === 'a') {
                  // Advance A -> B while persistent 503 fails pass 0's addLabels.
                  state.pr = { state: 'open', changed_files: 1, additions: 10, deletions: 0, head: { sha: 'b' }, base: { ref: 'main' } };
                  state.files = [{ filename: 'src/config.py', additions: 10, deletions: 0 }];
                }
                const err = new Error('Service Unavailable');
                err.status = 503;
                throw err;
              }
              for (const l of labels) state.labels.add(l);
              recordBot(labels);
              if (state.pr.head.sha === 'b' && !state.advancedToC) {
                // During recovery on B, right after addLabels adds configuration + size/S, advance B -> C and merge!
                state.advancedToC = true;
                state.pr = { state: 'closed', merged: true, changed_files: 1, additions: 80, deletions: 0, head: { sha: 'c' }, base: { ref: 'main' } };
                state.files = [{ filename: 'docs/file.md', additions: 80, deletions: 0 }];
              }
            },
            removeLabel: async ({ name }) => {
              if (!state.labels.has(name)) {
                const err = new Error('Not Found');
                err.status = 404;
                throw err;
              }
              state.labels.delete(name);
            },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return { labels: Array.from(state.labels).sort(), failed: errors.length > 0 };
    }

    async function scenarioStableHeadPartialWriteRemove503Recovers() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const state = {
        pr: { state: 'closed', merged: true, changed_files: 1, additions: 75, deletions: 0, head: { sha: 'final' }, base: { ref: 'main' } },
        files: [{ filename: 'docs/release.md', additions: 75, deletions: 0 }],
        labels: new Set(['testing', 'size/S']),
        events: [{ event: 'labeled', label: { name: 'testing' }, created_at: '2026-01-01T00:00:00Z',
                   actor: { type: 'Bot', login: 'github-actions[bot]' } }],
        failTestingRemovalsLeft: 3,
      };
      const errors = [];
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
            addLabels: async ({ labels }) => { for (const l of labels) state.labels.add(l); },
            removeLabel: async ({ name }) => {
              if (name === 'testing' && state.failTestingRemovalsLeft > 0) {
                state.failTestingRemovalsLeft -= 1;
                const err = new Error('Service Unavailable');
                err.status = 503;
                throw err;
              }
              state.labels.delete(name);
            },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return { labels: Array.from(state.labels).sort(), failed: errors.length > 0 };
    }

    async function scenarioStableHeadPermanentRemove503Bounded() {
      process.env.DISPATCH_VALIDATED_OPEN = 'true';
      const state = {
        pr: { state: 'closed', merged: true, changed_files: 1, additions: 75, deletions: 0, head: { sha: 'final' }, base: { ref: 'main' } },
        files: [{ filename: 'docs/release.md', additions: 75, deletions: 0 }],
        labels: new Set(['testing', 'size/S']),
        events: [{ event: 'labeled', label: { name: 'testing' }, created_at: '2026-01-01T00:00:00Z',
                   actor: { type: 'Bot', login: 'github-actions[bot]' } }],
        removeTestingCalls: 0,
      };
      const errors = [];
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
            addLabels: async ({ labels }) => { for (const l of labels) state.labels.add(l); },
            removeLabel: async ({ name }) => {
              if (name === 'testing') {
                state.removeTestingCalls += 1;
                const err = new Error('Service Unavailable');
                err.status = 503;
                throw err;
              }
              state.labels.delete(name);
            },
          },
        },
      };
      await run(github, manualContext, mkCore(errors), { log() {} });
      return {
        labels: Array.from(state.labels).sort(),
        failed: errors.length > 0,
        removeTestingCalls: state.removeTestingCalls,
      };
    }

    (async () => {
      const s503 = await scenarioPermanent503();
      const sRecoveryBC = await scenarioRecoveryAdvancesBToC();
      const sABCD = await scenarioFourRevisionsABCD();
      const sMerged = await scenarioMergedWhileQueuedAfterValidation();
      const sStableRemove503 = await scenarioStableHeadPartialWriteRemove503Recovers();
      const sStablePermanent503 = await scenarioStableHeadPermanentRemove503Bounded();
      console.log(JSON.stringify({ s503, sRecoveryBC, sABCD, sMerged, sStableRemove503, sStablePermanent503 }));
    })();
    """
    result = subprocess.run([node, "-e", harness], encoding="utf-8", capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["s503"] == {"labels": ["documentation", "size/M"], "failed": True}
    assert out["sRecoveryBC"] == {"labels": ["documentation", "size/M"], "failed": True}
    assert out["sABCD"] == {"labels": ["documentation", "size/M"], "errors": []}
    assert out["sMerged"] == {"labels": ["documentation", "size/M"], "errors": []}
    assert out["sStableRemove503"] == {"labels": ["documentation", "size/M"], "failed": True}
    assert out["sStablePermanent503"] == {
        "labels": ["documentation", "size/M", "testing"],
        "failed": True,
        "removeTestingCalls": 12,
    }
