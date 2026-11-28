---
name: triage-backlog
description: >-
  Work the plfog kanban board's open cards as one ordered queue. `groom` sweeps every card not Done,
  checks it is not already live, and gives it a priority, a size and story points; a plain run takes
  the next cards off the top of the queue (at most 3 and at most 13 points, so an XL is a whole
  session), moves them to In Progress and drives each with /drive. Use when the user types
  /triage-backlog, or asks to groom, size or point the backlog, or to pick up the next backlog work.
---

# /triage-backlog: the board is the queue

    /triage-backlog                 take the next cards and drive them
    /triage-backlog groom           sweep every open card: live check, priority, size, points
    /triage-backlog groom 412 1010  just these

The board fields are the whole state: a card is groomed when it has Priority, Size and Estimate, and
it is taken when its Status is In Progress. Nothing else is written down, so a second session reading
the board sees the same queue.

Every `gh` call is prefixed `GODEBUG=netdns=cgo` and runs as `HexagonStorms` (`docs/agents/issue-tracker.md`).
Dump the board once per run and work from the file:

    gh project item-list 1 --owner Past-Lives-Makerspace --limit 1000 --format json > <scratch>/board.json

The open cards are those whose `status` is not Done: Triage / Not Started and Backlog. In Progress and
later belong to someone already.

## 1. Groom

`groom` takes every open card; a plain run first grooms the open cards missing a field (cards filed
since the last sweep), then goes on to §2.

**Find out what is true, per card.** Give each read-only agent about eight cards (`Explore` is enough;
it has `gh` and grep). For each card the agent reads the issue and its comments, then:

- **Already live?** Merged PRs that name it (`gh pr list --state merged --search "<n>"`, and
  `git log --oneline --grep "#<n>"` on `origin/main`), fragments in `changelog.d/`, and above all the
  code: does `main` already do what the Expected behavior and Acceptance criteria say? A merged PR is a
  lead, not a verdict; the code is the verdict. A closing PR may have shipped only part of it.
- **Still true?** The files, models and screens the ticket names still exist and still behave as its
  Current behavior says. A ticket whose premise is gone (the code was rewritten, another ticket
  superseded it) is stale.
- **In flight?** An open PR that names it, or a `~/Code/plfog-wt/` worktree on a branch that does.
- **Blocked?** Open issues it depends on: GitHub's `blocked_by`, a `Blocked by` line, a "part 2 of 3"
  whose part 1 is open, a "after #N is live" in the body.
- **A decision missing?** A policy question the ticket leaves open (who controls it, who pays, who gets
  emailed). Name it in one line.
- **Size and priority** by `/create-issue` §5: the Size and points table, the one-size-up rule for
  money, auth and permissions, member-wide email or Discord, and real DDL, and the P0/P1/P2 rules.
  Partly live sizes only what is left.

The agent changes nothing and returns one JSON object per card:

    {"n": 412, "verdict": "not live" | "partly live" | "live" | "stale" | "in flight",
     "evidence": "<path:line, PR or commit, one line>", "left": "<what is still missing, if partly live>",
     "priority": "P1", "size": "M", "points": 5, "why": "<one line each for priority and size>",
     "blocked_by": [1300], "decision": "<the open question, or empty>"}

**Write what is safe to write.** For a card that is not live, not stale and not in flight, set each
field the board does not already have:

    gh project item-edit 1 --owner Past-Lives-Makerspace --url <issue url> --field Priority --value P1
    gh project item-edit 1 --owner Past-Lives-Makerspace --url <issue url> --field Size     --value M
    gh project item-edit 1 --owner Past-Lives-Makerspace --url <issue url> --field Estimate --number 5

That is fine for a handful of cards. A full sweep writes about 80 fields, and `item-edit --url`
makes several lookups per call: on 2026-11-28 the first 50 tripped GitHub's secondary rate limit,
which then refused writes for many minutes. For more than about ten writes, fetch the project and
field ids once (`organization.projectV2(number: 1)` with its fields and options), take the item ids
from the board dump, and send one `updateProjectV2ItemFieldValue` mutation per field with a few
seconds between them, from a background script that retries.

A value already on the board is Felix's and stays; where the sweep disagrees, the report says so
("board L, sweep M: the migration is choices only"). A Size and an Estimate that disagree with each
other get the Estimate that matches the Size.

A missing decision is one of two kinds. A question about how to build it (which pk to show, refuse or
warn) is one `/drive` asks at beat 1, so the card stays in the queue and the question goes on the
issue as a comment, where drive reads it. A question about whether to build it at all (a vendor that
is switched off, criteria never written, someone outside the repo to interview) takes the card out of
the queue: it gets the `needs-triage` label, and the question goes in the report. A partly live card
gets one comment saying what shipped (with the PR) and what is left, because the next builder needs
that and the body does not say it. Grooming notes on one card go in one comment, not several.

**Ask before closing.** A live or stale card is closed only on Felix's yes: one `AskUserQuestion`
question per card, four per call, opening "Issue: ..." (what the ticket asked) and "Finding: ..." (what
`main` does now, with the evidence). Options: close it (live as completed, stale as not planned, each
with a one-line comment carrying the evidence), keep it and groom it, or keep it with a rewrite owed.
An in-flight card is left alone and named in the report.

## 2. Order the queue

Every open, groomed card without `needs-triage`, without an open blocker and not in flight, in this
order:

1. An open `nightly-red` issue, always first: CLAUDE.md puts a red night before new work.
2. P0, then P1, then P2.
3. Within a priority, Triage / Not Started before Backlog. That column means Felix said "next", but
   it never lifts a P2 over a P0.
4. The oldest issue number first.

Felix reorders the queue by changing a card's Priority or moving it to Triage / Not Started, never by
anything this skill keeps. `groom` ends here: it prints the report and takes nothing.

## 3. Take the next cards

From the top of the queue, take cards while all hold: at most **3 cards**, at most **13 points** in
all, and the next card fits. The queue is strict: when the next card does not fit, stop there rather
than skipping ahead to a smaller one, or large cards never come up. The first card is always taken,
so an XL (13) is a session on its own and an L leaves room for at most an M.

Before taking a card, look once more, because the board may be a day old: the issue is still open, no
PR has opened on it since, and its blockers are still closed. Then move it:

    gh project item-edit 1 --owner Past-Lives-Makerspace --url <issue url> --field Status --value "In Progress"

That is the claim; another session reading the board skips it.

## 4. Drive them

Print the picks in one block, then `/drive` each in queue order in this session. Drive owns
everything from here: its questions, its plan gate for risky tickets, its agents, its stop at the PR.
Its engineer builds in the background, so the next pick's beat 1 starts while the one before builds.
An XL ticket that ships in parts drives its next open part, not the whole epic.

    Next from the board: 2 cards · 10 points
      #1242 P0 M 5  Tapping a push notification opens Home instead of the linked page
      #1188 P2 S 2  Drop the old instructor application fields
    Next after these: #1010 P2 L 8 (did not fit)

## 5. Report

For `groom`, one block:

    Groomed 51 · fields set on 45 · closed 3 · parked 5
      Live, closed     #908 (PR 1297), #1187 (superseded by #1295, PR 1296), #1279 (PR 1281)
      Parked           #832 #1110 wait on the Eventbrite appeal; #944 has no criteria yet
      Questions left   #780 roster read for pay at confirmation or at payout?  (on the issue)
      Disagreements    #1311 board L, sweep XL: three PRs, money and new tables
      Blocked          #1311 by #1310
      Queue top 5      #1347 #1003 #1242 #512 #407

For a plain run, the picks block from §4, and anything groomed on the way in.

## Stop rather than guess

- `gh` writes are rejected: check `gh auth status` and stop; a half-written board is worse than none.
- The queue is empty: say so and list what is held back by `needs-triage` or a blocker.
- A card's verdict is unclear after the agent's look: it is not live. Groom it and put the doubt under
  Disagreements, so nothing is closed on a guess.
