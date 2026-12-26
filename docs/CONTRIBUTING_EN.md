# Contributing Guide

Thank you for your interest in contributing! All kinds of contributions are welcome.

## 🐛 Reporting Bugs

1. Search [Issues](https://github.com/ZhuLinsen/daily_stock_analysis/issues) first to check if it has already been reported.
2. Create a new Issue using the **Bug Report** template.
3. Provide detailed reproduction steps and environment information.

## 💡 Suggesting Features

1. Search Issues to make sure the suggestion hasn't already been raised.
2. Create a new Issue using the **Feature Request** template.
3. Describe your use case and expected behavior in detail.

### Following up on inactive issues

After 30 days without activity, an issue receives a reminder. It can close automatically 14 days later. Update the issue description, reply or edit a comment to keep it active.
Issues pinned on GitHub and issues labeled `bug`, `enhancement`, `help wanted`, `good first issue`, `security` or `pinned` are exempt, as are local issues referenced in an open PR title or body. Include a reference such as `Refs #123` in the PR.

Manual runs of **Stale Issues & PRs** preview changes by default. Select `apply_changes` to write them. Daily scheduled runs apply changes automatically. Logs show pinned issues, issues linked to open PRs and issues subject to inactivity checks.

To check a PR opened before automatic labeling was enabled, run **PR Labeler** on the default branch with a single `pr_number`. Review the proposed additions and removals in the run summary. Enable `apply_changes` to recalculate and apply them. The four managed sizes are `size/S`, `size/M`, `size/L` and `size/XL`. Custom size labels are preserved.

## 🔧 Submitting Code

### Setting Up the Development Environment

```bash
# Clone the repository
git clone https://github.com/ZhuLinsen/daily_stock_analysis.git
cd daily_stock_analysis

# Create a virtual environment
python -m venv venv
source venv/bin/activate  # Linux/Mac
# venv\Scripts\activate   # Windows

# Install dependencies
pip install -r requirements.txt

# Configure environment variables
cp .env.example .env
# Edit .env and fill in the required API keys
```

### Contribution Workflow

1. Fork this repository.
2. Create a feature branch: `git checkout -b feature/your-feature`
3. Commit your changes: `git commit -m 'feat: add some feature'`
4. Push the branch: `git push origin feature/your-feature`
5. Open a Pull Request against `main`.

Use the PR title to describe what changes when it lands. Explain who benefits, which entry points are affected and how you verified the result. Include screenshots for visible Web, desktop or report changes. GitHub generates release notes from merged PR titles and labels. Maintainers confirm the category and archive the release, so contributors can skip editing `docs/CHANGELOG.md`.

### AI Assistance & Human Review Policy

Following mainstream open-source practices (such as Ghostty, LLVM, curl, and the Rust ecosystem), this project takes a **"welcome assistance, require human ownership, keep friction low"** approach:

- **Human review & ownership are required**: AI-assisted coding and test drafting are welcome, but the human submitter must **read and understand every line of the `git diff`**, verify key behavior, be able to explain the changes without AI, and take full responsibility for correctness and follow-up maintenance.
- **Author exemption**. Only PRs opened by ZhuLinsen are exempt from the checkbox, label and automatic closure. The workflow uses the GitHub user ID of the PR author. Maintainer edits do not exempt another author's PR. For a shared commit, each other open PR targeting main must still pass.
- **Required for other authors**. After reviewing the changes yourself, check the human review box in the PR description. Keep the template wording or replace that line with the English equivalent below. Missing, unchecked or duplicate declarations fail `human-review`. Saving an edit rechecks the description without a new commit. Review any further changes yourself. Please omit AI `Co-Authored-By` trailers.

  ```markdown
  - [ ] **Human review (required)**: I have read and understood every line of the final `git diff`, can explain the change independently, and take maintenance responsibility.
  ```

- **Automatic rechecks**. PR events trigger `Human review signal` without write permissions. On the default branch, `Human review declaration` reads the current authors and descriptions of open PRs from GitHub and publishes `human-review`. Merge conflicts or a first-time contributor awaiting workflow approval can delay this check. Maintainers can run the latter workflow manually on `main` to refresh statuses without closing PRs.
- **Seven-day grace period**. For non-exempt PRs targeting `main`, including existing PRs and drafts, the clock starts when the bot adds `needs-human-review`. Completing the declaration removes the label and cancels the timer. Pushes and comments alone do not reset it. The daily check at 02:17 UTC closes PRs still missing the declaration after seven full days. You can reopen after completing the declaration. This rule does not apply to issues.
- **PRs that may be closed directly without deep review**:
  1. Unreviewed autonomous AI PRs, or drive-by bots/agents batch-opening PRs across open issues;
  2. Commercial/promotional PRs, links with marketing tracking parameters (e.g. `utm_*`), or undisclosed transmission of user data to third-party services;
  3. Substantial external-format / broker statement parsers submitted without real anonymized samples or real end-to-end verification.
- **Discuss larger additions first**: Before adding a new data provider, search engine, broker parser, third-party dependency, or substantial feature, open an Issue first to align on necessity and samples. Regular bug fixes, doc corrections, and small focused improvements can go straight to a PR.

### Commit Message Convention

This project follows [Conventional Commits](https://www.conventionalcommits.org/):

```
feat:     New feature
fix:      Bug fix
docs:     Documentation update
style:    Code formatting (no logic change)
refactor: Code refactoring
perf:     Performance improvement
test:     Test-related changes
chore:    Build / tooling changes
```

Examples:

```
feat: add DingTalk bot support
fix: handle 429 rate-limit with retry backoff
docs: update README deployment section
```

### Code Style

- Python code follows PEP 8 (line length: 120).
- Write all runtime `logger.*` / `logging.*` messages in concise English; keep user-facing reports, notifications, and bot replies localized.
- Add docstrings to functions and classes.
- Add comments for non-obvious logic.
- Update module docs when changing user-visible contracts, config keys, or deployment steps; small bug fixes and non-contract tweaks do **not** need to append entries to `docs/full-guide.md` / `docs/full-guide_EN.md` (this avoids cross-PR merge conflicts and can be rolled up at release time).

### CI Checks

After opening a PR, CI will automatically run the following PR checks:

PRs that only change ordinary `docs/**`, non-governance Markdown, or `LICENSE` keep lightweight change detection, governance validation, and gate summarization, while skipping the three backend test shards, Docker, Web, and desktop packaging. Contract documentation, static API specifications, and Markdown fixtures read directly by offline tests still trigger backend tests. Governance assets such as `AGENTS.md`, `.github/instructions/**`, and `.agents/skills/**` are still validated by `ai-governance`; runtime-affecting text files such as configuration, dependency, and workflow files still run their corresponding full checks.

| Check | Description | Required |
|-------|-------------|:--------:|
| `backend-gate` | `scripts/ci_gate.sh` — py_compile + flake8 critical errors + English log check + offline pytest (including symbol recognition and YFinance conversion) | ✅ |
| `docker-build` | Docker image build and key module import smoke test | ✅ |
| `web-gate` | Path-based Web lint, build, tests and Playwright screenshots in the `web-ui-evidence-<head SHA>` artifact | ✅ (when triggered) |
| `pr-review` | Automatic PR triggering is temporarily paused. Maintainers can still run it by PR number through `workflow_dispatch`; it reads PR metadata and diff through the GitHub API and never checks out or executes fork PR code. | ❌ (advisory) |
| `pr-labeler` | Runs automatically via the GitHub API on PR open/update to apply path and size labels without checking out or executing fork PR code. | ❌ (advisory) |

`./scripts/test.sh code` and `./scripts/test.sh yfinance` remain available and run the same pytest cases as offline CI. Install the test dependencies from `.github/requirements-ci.txt` first.

Separately, the repository also has a non-blocking `network-smoke` workflow in `.github/workflows/network-smoke.yml`, but it is only triggered by `schedule` and `workflow_dispatch`, not by pull requests.

**Running checks locally:**

```bash
# Backend gate (recommended)
python -m pip install -r .github/requirements-ci.txt
./scripts/ci_gate.sh

# Check runtime Python logs for English-only messages
python scripts/check_english_logs.py

# Frontend gate (only if you changed apps/dsa-web/)
cd apps/dsa-web
npm ci
npm run lint
npm run build
```

### Documentation Sync Rule

When modifying a Chinese-language core document (e.g., `docs/full-guide.md`), your PR description **must state** whether the corresponding English document has been updated. If not updated, explain why.

### Version releases

The release workflow resolves the version tag to a full commit SHA. The backend gate shards, Docker builds and desktop builds use that commit. Before publication of public image tags, the workflow checks that the current run has unexpired release notes and Windows and macOS artifacts. Re-run the entire release workflow if the artifacts have expired.

## 📋 Product Direction & Priority Areas for Contribution

The project already has a complete end-to-end workflow and follows a **"do less, better"** principle: prioritize subtraction, simplicity, and core reliability over adding niche features, duplicate config templates, parallel entry points, or low-frequency toggles. **Before developing a substantial new feature, we recommend opening an Issue first to align on necessity and scope; regular bug fixes, UX improvements, and small focused enhancements can be submitted directly as PRs.**

Priority areas (ordered by priority; see [README](../README.md) for core entry points):

- 🐛 **Core bug fixes & reliability** (data ingestion, analysis quality, timeout/fallback isolation, notification delivery)
- ✨ **Simplification & subtraction** (streamlining config/UX, removing redundant paths, improving diagnostics)
- ⚡ **Performance & deterministic tests** (covering real risk paths)
- 📖 **Accurate, concise documentation** (aligned with executable code without duplicating guides)
- 🧩 **High-value core capabilities aligned in an Issue first** (clear, frequent user value without adding unnecessary complexity)

## ❓ Questions

Feel free to:
- Open an Issue for discussion.
- Browse existing Issues.

Thank you for contributing! 🎉
