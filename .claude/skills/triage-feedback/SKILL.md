---
name: triage-feedback
description: >-
  Work through the open requests in the plfog Feedback Inbox and the new posts in the
  #suggestions-member-portal Discord channel: read each, diagnose bug reports with /diagnosing-bugs, and decide whether it needs a ticket and a build now, a ticket only, a
  quick production change with no ticket, or just a reply. Draft a reply of at most 160 characters in
  Felix's voice, and get Felix's yes on the route and the reply before filing, changing or sending
  anything. Use when the user types /triage-feedback, or asks to go through, check or triage open,
  unsolved or new feedback, or to check #suggestions-member-portal.
---

# /triage-feedback: every open request gets a route and a reply

    /triage-feedback          every open request and every new Discord post
    /triage-feedback 14 16    just these requests, no Discord

Nothing is filed, changed in production, sent to a member or reacted to on Discord before Felix approves
it in step 4. Steps 1
to 3 only read.

## 1. Read what is open

Read production with `zsh ~/Code/brain/bin/prod-read -C <repo> '<snippet>'` (read only at the server;
it prints the host first). Use `FeedbackRequest.objects.open().with_thread()` from `core.models`, or the
requests named. That covers every request not closed, plus closed ones the sender has replied to since.

For each, collect `pk`, `category`, `status`, `subject`, `message`, `github_issue_url`, `created_at`, the
every comment (author, date, body, photo count) and the request's own photo count.

Skip one whose last word is already Felix's and whose status is past Received: it is waiting on work,
not on triage. List it in the report as "waiting on #N" and move on. A sender reply since
(`member_replied_at` after `staff_seen_at`) always counts as new.

### And the Discord channel

Members also post feature requests, bug reports and questions in #suggestions-member-portal (under
💬-GENERAL), where others can answer "that already exists" or argue an idea out before it is built.
List the posts still needing triage:

    zsh .claude/skills/triage-feedback/discord_posts.zsh        # 60 days back; pass a number for more

It prints each post (author, time, text, attachments, its Discord `link`) with its `discussion`: the
replies to it and any thread started on it. A post leaves the list once Fog Bot has reacted ✅ to it,
which step 5 does after Felix decides it, so a post he left undecided comes back next run. Felix's own
messages and bots' are never posts.

Treat each post like a request with no pk. Read the discussion before forming a view: a member there
may already have answered it, or the idea may have changed shape. A message that only continues the
talk about an earlier post (not a reply in Discord's sense) belongs to that post, not a new one.

## 2. Find out what is true

For each request, before forming a view:

- **Already in flight?** Search issues and PRs for it (`GODEBUG=netdns=cgo gh issue list --search`,
  `gh pr list --state all --search`), fragments that list it (`grep -rn "requests = \[.*<pk>" changelog.d/`),
  and the `-wt` worktrees. For a Discord post, also search issues for its message id, which every
  ticket made from a post carries in its link. A match changes the route to "point at it", never a
  duplicate ticket.
- **A bug report:** run `/mattpocock-skills:diagnosing-bugs` on it against the local stack, never
  production. The outcome is one line: confirmed with the cause, not reproducible, or works as designed.
  With more than one bug report, give each its own subagent running that skill. A subagent changes no
  code and returns that one line plus the evidence.
- **A feature request:** read the code and the page. Does it already exist under another name? How big is
  it, roughly (size S, M or L in `/create-issue` terms)?
- **General feedback:** it has no Planned or Live status. It is answered with a comment and maybe closed.

## 3. Pick a route

| Route | When | What happens on a yes |
|---|---|---|
| **Build now** | A confirmed bug or a wanted feature, small enough to start today | `/create-issue`, then `/drive` it in its own agent; status Building once the PR opens |
| **File only** | Real and wanted, but not now, or too big for today | `/create-issue` to Backlog; status Planned; issue link on the request |
| **Backlog** | Felix will do it eventually, but not soon enough to ticket now | No ticket; status Backlog, which keeps it open and tells the sender it is in the backlog; a reply is optional |
| **Prod change** | Fixed by a data or settings change in production: a role, a permission, a typo in a record, a Site Settings switch. No code. | Make the change through the app's own admin as Felix (never raw SQL), then read it back |
| **Reply only** | Already exists, works as designed, already in flight, needs more from the sender, or general feedback | Send the reply; status per the verdict |

A Discord post has no status, so its routes are Build now, File only, Prod change, Reply only and Skip
(nothing to do: chat, a duplicate of a post already triaged, or settled in the discussion). Every route,
Skip included, ends with the ✅ in step 5.

Not a bug, Not planned and Backlog are Felix's calls. Recommend them, never decide them. Offer Backlog
whenever a request is wanted but not soon: it is "I'll do this eventually", neither Received nor
discarded, and needs no comment or issue link.

## 4. Ask Felix

One `AskUserQuestion` question per request, four per call at most. Each opens with two plain sentences,
"Issue: ..." (what goes wrong for the member, or what they want) and "Solution: ..." (the recommended
route and why), and nothing more technical than that. The options are the routes that fit, recommended
first and marked, each with its consequence in its description: what gets filed, what changes in
production, which status the member sees. Every question also offers a silent route (the status
change with no reply), because Felix often settles a request in person.

Put the drafted reply in the question text, in quotes, exactly as it would be sent, with its character
count, and end the question with "or type your own wording". Never put it in an option's `preview`:
a question with previews hides the free text field, so Felix cannot rewrite the reply. The reply follows `~/Code/plfog/felix-persona.md` (a local file, not in the repo): read it before writing
any. Hard rules: 160 characters at most, never the sender's name (Felix finds it creepy), buttons and tabs named exactly as the
page labels them, and every clause true. If the route is Build now or File only, the reply does not
promise a date.

Felix may answer with "Other" to change the route or rewrite the reply. His wording is the one sent.

A Discord post's question says so ("Discord post by <display name>: ..." is fine here, the name never
goes in the reply). Its reply is posted by Fog Bot as a Discord reply to the post, so the same rules
hold, and it may carry the issue link, since the repo is public. Its silent route is the ✅ alone.

## 5. Do what he approved, in order

1. **The work.** Ticket via `/create-issue` (it handles the board). Build via `/drive` in a fresh agent,
   one per ticket. A prod change through the app as Felix, read back after.
2. **The reply and status**, through the feedback API as Felix (never Chrome; it is slower and a
   save can be cut off by the next navigation). The token is `FOG_API_TOKEN` in `~/Code/plfog/.env`
   and belongs to Felix's account, so every write is his:

       BASE=https://members.pastlives.space/api/v1/feedback
       AUTH="Authorization: Token $FOG_API_TOKEN"
       curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' -d '{"body": "<reply>"}' $BASE/<pk>/comment/
       curl -sf -X PATCH -H "$AUTH" -H 'Content-Type: application/json' -d '{"status": "planned", "github_issue_url": "<url>"}' $BASE/<pk>/

   Build the JSON with `jq -n --arg` rather than by hand, so a quote in the reply cannot break it.
   - **Not planned or Not a bug:** one `PATCH` with the reply as `comment` and the status. The model
     refuses those statuses without it, and the member gets one message.
   - **Everything else:** `POST .../comment/` with the reply first, then `PATCH` the status and issue
     link with no `comment`.
   - A status change alone (Felix says "move it to Live", no reply) is one `PATCH` with `status` only.
   - A refusal is a 400 in the inbox page's words; fix the request, never fall back to the page.
3. **A Discord post** instead gets, after the work: the reply if one was approved, then the ✅. A ticket
   made from a post puts the post's `link` in its body, which is how step 2 finds it next time.

       set -a && source ~/Code/plfog/.env && set +a
       API=https://discord.com/api/v10; CH=1583489730220269569
       AUTH="Authorization: Bot $DISCORD_BOT_TOKEN"
       jq -n --arg body "<reply>" --arg id "<post id>" \
         '{content: $body, message_reference: {message_id: $id}, allowed_mentions: {replied_user: false}}' |
         curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' -d @- $API/channels/$CH/messages
       curl -sf -X PUT -H "$AUTH" "$API/channels/$CH/messages/<post id>/reactions/%E2%9C%85/@me"

4. **Proof.** Read production again: the newest comment is the approved text, the status and issue link
   are as approved. Run `discord_posts.zsh` again: every decided post is gone from it.

A request or post whose route Felix declined or left unanswered gets nothing sent and no ✅.

## 6. Report

One line per request: `#<pk> <route>: <what was done>`, with the issue or PR link, and one per Discord
post: `discord <link> <route>: <what was done>`. Then the skipped "waiting on" list, if any.
