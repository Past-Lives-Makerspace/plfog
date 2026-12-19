# changelog.d — one fragment per change

**Every PR adds exactly one file here.** That is the whole release ritual. No PR edits
`plfog/version.py`, and no PR names a version number, so two PRs open at once cannot collide
and a rebase cannot leave a stale number behind.

CI fails a PR that adds no fragment. If a change genuinely has no release in it (a README
typo, a comment), add the `no-changelog` label instead.

## The file

Name it `<pr-number>-<short-slug>.toml`. The PR number makes the filename unique without
anyone having to think about it. If you do not have the number yet, use the branch slug and
rename later — nothing reads the filename except a same-day tie-break in display order.

```toml
# changelog.d/394-composer-drafts.toml
bump = "minor"
date = "2026-09-13"
title = "The class composer keeps what you typed"
changes = [
  "If the page reloads or you close the tab while writing a class, your next visit offers back what you had typed.",
  "Once a class saves, the kept copy is cleared.",
]
```

| key | required | meaning |
|---|---|---|
| `bump` | yes | `patch`, `minor` or `major`. See below. |
| `audience` | no (`members`) | `members`, `internal`, or a list of who the change is for. See below. |
| `date` | for `members` | `YYYY-MM-DD`. Today's date when you write it; a day's drift on a slow PR is invisible to members and nothing computes off it but sort order. |
| `title` | for `members` | The Discord headline and the changelog heading. |
| `changes` | for `members` | The bullets. Plain member-facing language: no jargon, no PR numbers, no commit hashes. |
| `feature` | for `guidance` past `none` | The feature this change belongs to, a key in `core/guidance.py` like `guild.cubbies`. See below. |
| `guidance` | no (`none`) | How much teaching ships with it: `none`, `link`, `shots` or `tour`. See below. |
| `shots` | for `guidance` `shots` or `tour` | The `[[shots]]` blocks, one captioned screenshot per step, in order. See below. |
| `screenshot` | no | A feature-shot slug for the release email's card. |
| `requests` | no | Feedback request numbers this change delivers, like `[12, 15]`. See below. |
| `target` | no | The control the change lands on, a key the same PR places on it as `data-guidance-target`. See below. |

## `audience`, `feature` and `guidance`: who it is for and where it lives

What's New (#1007) sorts entries by role and links each one to its feature, so a member-facing
fragment says both:

```toml
audience = ["members", "guild-staff"]
feature = "guild.cubbies"
guidance = "link"
```

`audience` as a list names who the change is for. The four What's New tabs are `members`,
`instructors`, `guild-staff` and `admins`; the finer keys show as a chip on the entry and roll up
to a tab:

| key | rolls up to |
|---|---|
| `guild-leads`, `orientors`, `treasurers`, `class-reviewers`, `equipment-managers` | `guild-staff` |

Name every role the change touches: a tool for admins and the thing members see from it is
`["members", "admins"]`. The plain string `audience = "members"` still means `["members"]`, and
`"internal"` is still an internal fragment; `internal` never sits in a list.

`feature` is the key registered in `core/guidance.py` for the thing the change belongs to. The
registry holds what does not change between releases (the title, where it lives, the steps and
a tour); the fragment holds what did. A change with no feature of its own (a copy fix
across the portal, a sign in bug) names none.

`guidance` is how much teaching the PR ships, and it is also the `**Guidance:**` line of the PR
body; CI fails the two when they differ.

| level | what ships |
|---|---|
| `none` | The entry. Nothing to open. |
| `link` | The entry with Open it, which goes where `feature` lives. |
| `shots` | `link`, plus the captioned screenshots the entry walks through, listed below as `[[shots]]` (#1050). |
| `tour` | `shots`, plus a Guided Tour registered on the feature (`core/tours.py`). |

Anything past `none` needs a `feature`. `shots` and `tour` list their steps as `[[shots]]`
blocks, one per picture, in order; `tour` also needs the feature to register a tour key. A
`tour` means a tour plus shots, never a Help Center article: no level adds one (#1009).

```toml
guidance = "shots"

[[shots]]
caption = "On the Write step, pick a class under Feature a class."

[[shots]]
caption = "The preview shows the card under your message, with a Register button."
frame = "phone"
```

The pictures are `guidance/<fragment-slug>/step-1.png`, `step-2.png` and so on on the media
bucket, numbered by position, so a shot names no file; `frame = "phone"` is the one other key,
for phone-only UI. The `fragment` check HEADs each one and fails naming the first that is
missing. `docs/GUIDANCE.md` says how to pick the level, take the shots to the standard frame and
upload them (`scripts/upload_screenshot.py --guidance <slug>`), and that a screen change remakes
its shots in the same PR.

## `target`: landing on the control that changed

Open <feature> on a What's New entry goes where `feature` lives: a page, or a tab. A change to one
control on an existing page names that control, so the button lands on it rather than on the page
around it (#1051):

```toml
feature = "admin.email-members"
guidance = "link"
target = "announcements.feature-class"
```

`target` is a key in the help key grammar (`core.help_registry.KEY_PATTERN`, `area.control`), and
the same PR puts it on the control as `data-guidance-target="announcements.feature-class"`. The
button then reads "Open Email Members" and adds `?show=announcements.feature-class` to the URL; on
arrival the control is scrolled into view and ringed in gold under a popover with the entry's title
and first bullet, cleared by a click anywhere or Esc. A viewer whose role does not render the control
sees nothing. With the modal open on that very page the button reads "Show me" and rings the control
in place; an entry for the page it is on with no `target` draws no button at all.

Rules: a `link` or `shots` fragment for a change to an existing page names a `target`; the
`fragment` check rejects a `target` outside the grammar or without a `feature`;
`tests/hub/guidance_targets_spec.py` fails a `target` no template carries. A new feature whose page
is itself new needs none: the page is the destination. The field applies from #1051 on; nothing
backfills it onto merged fragments.

## `requests`: telling the people who asked

When a change delivers something a member asked for on the Feedback page, list the request
numbers (the number on the request's page in the admin Feedback inbox):

```toml
requests = [12, 15]
```

Once the web service is serving the release that carries this fragment, the next
`run_scheduled_tasks` tick (the `announce_live_requests` job) marks each listed request Live,
Fixed for a bug, and tells its sender once, linking to this entry in the changelog. Rules:

- Positive whole numbers, no repeats, and only on a `members` fragment; anything else fails
  the `fragment` check with a message naming the file.
- The numbers never appear anywhere members read: not on Discord, not in the release email,
  not in the changelog.
- A request already Live, or already told it is live, is skipped; so is a number that does
  not exist or a request that is general feedback. Each skip is logged on the job's run, never
  an error.
- Re-running the job, redeploying or sweeping the fragment never notifies twice. A sweep
  freezes the entry without `requests`.



- **`patch`** — a fix to something already live on production. Members lived with the bug, so
  it is member-facing and it gets bullets.
- **`minor`** — anything net-new members can see or do.
- **`major`** — every app store release (Android or iOS) is a major; sweep first. The
  release PR runs the sweep (see below) and adds the one `major` fragment announcing the app,
  so the portal lands on an exact `X.0.0` alongside the store build. Two unswept majors are
  approximated, not rejected, because the fold runs at app import and refusing there would
  mean the app does not boot.

The version is the fold of every fragment here over `changelog/base.json`, computed in
`plfog/changelog.py`. Nothing writes it down, which is why nothing can get it wrong.

## `audience = "internal"`

A tooling or test PR still moves the version, and members should hear nothing about it:

```toml
bump = "patch"
audience = "internal"
```

That is the whole file. It needs no title and no bullets, because inventing prose for a
release that gets published nowhere is how entries end up stamped at versions Discord never
posts.

### Features in a closed beta

A feature open only to members an admin turns it on for takes `internal` fragments, even for
changes its testers can see, until it opens to everyone. Its testers hear about fixes from
whoever runs the beta, and members hear about it once, in the launch announcement. Opening it
is its own PR: it ships the members fragment and takes the key off this list.

| Feature key | In beta since |
|---|---|

No feature is in a closed beta now; add a row when one starts.

## Refining a fragment

**A fragment is announced the moment its own PR merges.** That is the fact everything below
hangs on: `release.yml` announces whatever a push *added*, so the window in which editing a
fragment changes what members hear is the window before your PR merges — not "before the next
sweep".

**Inside your own PR, edit the fragment rather than adding a second one.** A reviewer asks for
another bullet, you fix something on the branch: update the fragment that is already there and
the combined result goes out once, when the PR merges.

**After your PR merges, that fragment is spent.** Editing it corrects the in-app changelog and
announces nothing at all — not the edit, not the original again. So a polish fix to a feature
that shipped last week needs its own fragment if members should hear about it, and needs
nothing if they should not. Do not fold a real new bullet into a merged fragment expecting
members to see it; they will not.

A fix to something already live on production is its own `bump = "patch"` fragment — members
lived with the bug, so it is news.

## Sweeping

`changelog.d/` grows until someone sweeps it: move the entries into `changelog/history.json`,
set `changelog/base.json` to the current `VERSION`, and delete the fragments. That is the new
"start a fresh release line", and it is a deliberate housekeeping PR: before a `major`, which
only folds to an exact `X.0.0` over a fresh base, or right after the release email goes out,
since the email offers exactly the unswept fragments as its cards.

`scripts/sweep_changelog.py` does it. Fetch first, read the plan, then write it:

```sh
git fetch origin
.venv/bin/python scripts/sweep_changelog.py            # print the plan, touch nothing
.venv/bin/python scripts/sweep_changelog.py --write    # apply it
```

It decides each fragment against `origin/main` (`--ref` to name another branch):

- **On `main`: swept.** A `members` fragment is frozen into `history.json` exactly as the
  changelog shows it (title, bullets, slug, audiences, feature, guidance, target, shots), plus
  the version its push shipped as, which it folds from git history so no number is guessed.
  An `internal` one gets no entry, as the changelog already leaves it out. Each is counted into
  the new `base.json` and its file deleted. `requests` are not frozen: run the sweep only once
  `announce_live_requests` has told every listed request (an unknown or general feedback number
  never will, so note those in the PR).
- **Added on `main` once but gone from it: already swept.** The file is deleted; nothing is
  frozen or counted twice.
- **Never on `main`: kept.** The branch's own fragment, such as the release PR's `major`, stays
  and folds over the new base.

So it is safe to re-run: after merging a newer `main` into the release branch, run it again
right before merge and it sweeps only what arrived since. With nothing to sweep it says so and
changes nothing. The sweep never moves `VERSION`; only the fragments left after it do.

Nothing breaks if you never sweep. It is tidiness, plus what keeps a major's number exact.

## Entries that are owed but deliberately unwritten

A member-facing fix can ship with no fragment on purpose, when the fix cannot be confirmed
yet and announcing it is the step a revert cannot undo. That is a debt, not a decision, and
it needs somewhere to live: **file an issue.** The old `VERSION` literal carried these as a
comment block above it, which is exactly how one nearly got deleted when the literal did
(#397, the v1.54.1 top bar phone fix, still owed pending a real-iPhone confirm).
