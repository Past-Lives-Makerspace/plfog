# plfog - Past Lives Makerspace

Django app for membership, guilds, classes and studio rental at Past Lives Makerspace (Portland, OR).

Read before changing code:
- [STANDARDS.md](STANDARDS.md): how code is built and tested here, and the traps that have cost real time. The review bot holds every PR to it.
- [CONTRIBUTING.md](CONTRIBUTING.md): before writing an issue or a PR description; CI checks PR descriptions against it.
- [CODEBASE_INDEX.md](CODEBASE_INDEX.md): the app map. Each app's own `AGENTS.md` carries its detail.
- [FRONTEND.md](FRONTEND.md): before touching a template, CSS or a page.

## Environments

Production is **Render**, deployed from `main`. There is no staging environment: local dev, which defaults to SQLite, is the only other one. Configuration is environment variables, read in `plfog/settings.py`.

## Releases

A PR ships one fragment in `changelog.d/` and leaves every version number alone; the version is folded from fragments at import. `changelog.d/README.md` is the contract for writing one, refining it and knowing when it is spent.

Merging to `main` deploys to Render and `release.yml` announces the fragments that push **added** on Discord, so a merge is always a human's call. When a release went out and members heard nothing, the one lever is `gh workflow run release.yml`, which re-announces the newest member-facing fragment; check first that the post really is missing, because a Discord post cannot be unsent. `python manage.py announce_release` sends the release email and also posts to Discord, so it is a separate announcement, never a retry.

## Review and merge

PastLivesReviewBot reviews a PR against `.github/bot-review-prompt.md` (the single source of truth for blockers) when it is opened as ready, reopened or marked ready, and approves it when nothing blocks. It reads the diff only. The `bot-review` label asks for a re-review; `no-bot-review` opts out. Each review runs on the PR author's own Claude account, the repository secret `CLAUDE_TOKEN_<LOGIN>` (Dependabot's PRs bill whoever adds `bot-review`); with none on file the bot reviews nothing and says how to add one. `.github/CODEOWNERS` and the ruleset's code owner rule make the bot's approval the only one that merges, except merge-migration PRs and dependency bumps (requirements, `mobile/package*.json`, workflows), which Felix may approve.

`main` merges on one approval plus the `lint`, `affected`, `e2e`, `fragment` and `description` checks. `affected` runs the specs a PR's diff can break (`.github/scripts/affected_specs.py`: the spec files it changes and every spec of each app it touches; a change outside any app runs them all) on four runners, and fails when the changed lines are under 98% covered, branches included. The full suite runs nightly on `main` (`nightly.yml`); a red night opens or comments on the one `nightly-red` issue, and fixing it comes before new work. The merge queue is on (back on 2026-12-09, after `main` split its membership migrations three times in one day): a PR merges through **Merge when ready**, which reruns the required checks on top of everything queued ahead of it, so two PRs that are each green cannot break `main` together. Auto-merge is off, and `gh pr merge <n>` fails with "Auto merge is not allowed" even on a clean PR. Queue it through the GraphQL mutation instead: `id=$(gh pr view <n> --json id -q .id); gh api graphql -f query="mutation{enqueuePullRequest(input:{pullRequestId:\"$id\"}){mergeQueueEntry{state position}}}"`. The split it stops is two PRs adding the same migration number to one app: Render's deploy then stops at `migrate` with "multiple leaf nodes" and production keeps the old release. `migration-merge.yml` stays as the net for a merge that bypasses the queue: on every push to `main` it finds a split graph, opens a PR with the merge migration (as PastLivesReviewBot, labelled `no-bot-review`, so a human approves it) and opens or comments on the one `migration-conflict` issue. It never merges; merging that PR is what lets `main` deploy again. Prove it with `gh workflow run migration-merge.yml -f selftest=classes`.

Before editing `.github/workflows/bot-review.yml`, read its header: it runs with secrets on fork PRs and stays safe only by reviewing the diff as text.

## Agent skills

### Issue tracker

GitHub issues on this repo, written in the Ticket form's shape and placed on the kanban board; `/create-issue` files one. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles use labels of the same name; `bug`, `enhancement` and `wontfix` already exist here. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` is the glossary and `docs/adr/` holds the decisions. See `docs/agents/domain.md`.
