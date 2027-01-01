# plfog - Past Lives Makerspace

Django app for membership, guilds, classes and studio rental at Past Lives Makerspace (Portland, OR).

Read before changing code:
- [STANDARDS.md](STANDARDS.md): how code is built and tested here, and the traps that have cost real time. The review bot holds every PR to it.
- [CONTRIBUTING.md](CONTRIBUTING.md): before writing an issue or a PR description; CI checks PR descriptions against it.
- [CODEBASE_INDEX.md](CODEBASE_INDEX.md): the app map. Each app's own `AGENTS.md` carries its detail.
- [FRONTEND.md](FRONTEND.md): before touching a template, CSS or a page.

## Ground rules

**Scope.** Build the ticket's acceptance criteria and nothing past them: no option, setting or abstraction nobody asked for. Prefer Django and installed libraries to new code, and reuse what is below and the components in FRONTEND.md.

**Security** (STANDARDS.md section 5):
- Every view checks who may use it, reads included.
- CSRF stays on; `csrf_exempt` only for a request that authenticates itself (a signature or a token).
- HTML a person typed goes through `core/html_sanitize.py`.
- A public form that sends email or creates rows is rate limited.
- A view serves only its surface (`request.surface`: members, the public classes host, tours).
- The repo is public: no secrets, member names, emails or production data in code, specs, fragments or PR text.

**Tests.** Every change ships specs in the same PR, under `tests/<app>/`; CI fails changed lines under 98% covered, branches included. Run what the `affected` check runs: `python .github/scripts/affected_specs.py origin/main | xargs -r pytest`.

**Class post captions name each instructor with their Instagram @handle** (Morlock, 2026-12-17: "in the copy of each post, always include the ig handle of instructors"; "make sure this doesn't happen again"). The handle comes only from the instructor's own contacts (`MemberContact.instagram_handle`), never guessed. A class post whose instructor has no handle on file, or whose caption leaves one out, waits in the Inbox: `Submission.schedule` refuses it and says who is missing (`social.class_post_rules.handle_problems`). Never weaken that gate to get a post out; add the handle to the instructor's contacts.

**Protected surfaces.** A change to `.github/`, the coverage or pytest settings in `pyproject.toml`, `requirements*.in`, a `conftest.py`, or a migration that deletes data needs an issue that says why.

### Use what exists

| Need | Use |
|---|---|
| Permissions | `hub/view_as.py` decorators, `membership/permissions.py`, `classes/access.py`, `Member.has_admin_capability` |
| Email | `core.email.send` (logs every send) |
| Notifications | a trigger in `core/triggers.py`, sent with `core.events.emit.emit` |
| Discord | `core/integrations/discord_channel.py` to post; the bot in `core/events/discord_*.py` |
| Work after a save | `@task` and `core.tasks.enqueue_on_commit` |
| Scheduled jobs | a `ScheduledJob` in `core/scheduled_jobs.py` |
| Sanitizing | `core/html_sanitize.py` |
| Rate limits | `core/abuse_limits.py`; login codes use allauth's `ACCOUNT_RATE_LIMITS` |
| Calendar feeds | `membership/ical.py` |
| Uploads | `core/images.py` to check and normalize, `core/files.py` to clean up |

## Environments

Production is **Render**, deployed from `main`. There is no staging environment: local dev, which defaults to SQLite, is the only other one. Configuration is environment variables, read in `plfog/settings.py`.

## Releases

A PR ships one fragment in `changelog.d/` and leaves every version number alone; `changelog.d/README.md` is the contract.

Merging to `main` deploys to Render and `release.yml` announces the fragments that push **added** on Discord, so a merge is always a human's call. When a release went out and members heard nothing, `gh workflow run release.yml` re-announces the newest member-facing fragment; check first that the post really is missing, because a Discord post cannot be unsent. `python manage.py announce_release` is a separate announcement (email and Discord), never a retry.

## Review and merge

PastLivesReviewBot reviews the diff against `.github/bot-review-prompt.md`, the single source of truth for blockers, when a PR is opened ready, reopened or marked ready, and approves it when nothing blocks. The `bot-review` label asks for a re-review; `no-bot-review` opts out. Each review runs on the PR author's own Claude account, the repository secret `CLAUDE_TOKEN_<LOGIN>` (Dependabot's PRs bill whoever adds `bot-review`); with none on file the bot reviews nothing and says how to add one. `.github/CODEOWNERS` and the ruleset's code owner rule make an approval from the bot or Felix the only one that merges; Felix approves the PRs the bot cannot, such as Dependabot's and merge migrations.

A push dismisses an approval, and the last push must be approved by someone other than its pusher. After pushing to an approved PR, remove the `bot-review` label and add it again.

`main` merges on that approval plus the `lint`, `affected`, `e2e`, `fragment` and `description` checks. The full suite runs nightly (`nightly.yml`); a red night opens or comments on the one `nightly-red` issue, and fixing it comes before new work.

A PR merges through the merge queue, which reruns the required checks on top of everything ahead of it, so two green PRs that add the same migration number cannot break Render's deploy together. When a maintainer says merge: `gh pr merge <n>` fails with "Auto merge is not allowed", so run `id=$(gh pr view <n> --json id -q .id); gh api graphql -f query="mutation{enqueuePullRequest(input:{pullRequestId:\"$id\"}){mergeQueueEntry{state position}}}"`. A merge that bypasses the queue and splits the graph gets a merge-migration PR from `migration-merge.yml` for a human to approve; merging it lets `main` deploy again (`gh workflow run migration-merge.yml -f selftest=classes` proves the net).

Before editing `.github/workflows/bot-review.yml`, read its header: it runs with secrets on fork PRs and stays safe only by reviewing the diff as text.

## Agent skills

Issues: `docs/agents/issue-tracker.md` (`/create-issue` files one). Triage labels: `docs/agents/triage-labels.md`. Domain: `CONTEXT.md` is the glossary and `docs/adr/` holds the decisions (`docs/agents/domain.md`).
