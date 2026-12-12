# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues on `Past-Lives-Makerspace/plfog`, and issues are cards on the kanban board (GitHub project 1 of the org). Use the `gh` CLI for all operations.

## House rules

- An issue's body follows [CONTRIBUTING.md](../../CONTRIBUTING.md) and the Ticket form (`.github/ISSUE_TEMPLATE/ticket.yml`): the form's labels as `### ` headings, in the form's order. Blank issues are disabled, and `gh issue create` bypasses the form, so the shape is the writer's job.
- Every new issue is typed (Bug, Feature, Task) and labelled (`bug`, `enhancement`, `documentation`, or none), and carries Priority, Size and Estimate on the board. `/create-issue` (`.claude/skills/create-issue/SKILL.md`) does all of this from prose and is the way to file one; a hand-run `gh issue create` reproduces its §5 and §6.
- Where an issue stands in the work is the board's Status column (Backlog, Triage / Not Started, In Progress, In Draft (Awaiting Mock/Screenshot Approval), In Bot Review, Ready to Merge, Done), read visually. Labels never stand in for it.

## Conventions

- **Create an issue**: `/create-issue <prose>`. By hand: `gh issue create --title "..." --body-file <file> --label enhancement --type Feature`, then `gh project item-add 1 --owner Past-Lives-Makerspace --url <url>` and one `gh project item-edit` call per board field.
- **Read an issue**: `gh issue view <number> --comments`, filtering comments by `jq` and also fetching labels.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v`; `gh` does this automatically when run inside a clone.

## Pull requests

PRs are not a request surface: triage reads issues only. GitHub shares one number space across issues and PRs, so resolve a bare `#42` with `gh pr view 42`, then `gh issue view 42`.

## When a skill says "publish to the issue tracker"

File a GitHub issue through `/create-issue`, so it lands in the Ticket shape with a type, a label and its board fields. Hand it the skill's draft as the prose; `/create-issue` fills current behavior by reading the code, never from the draft alone.

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> --comments`.
