---
name: triage-discord-ideas-and-bugs-channel
description: >-
  Work through the new posts in the #🐞-portal-ideas-and-bugs Discord channel (once #suggestions-member-portal): read each with its discussion, find out what is true in the code and in production, and decide whether it needs a ticket and a build now, a ticket only, a quick production change, just a reply, or nothing. Draft a reply of at most 160 characters in Felix's voice, and get Felix's yes on the route and the reply before filing, changing, posting or reacting. Use when the user types /triage-discord-ideas-and-bugs-channel, or asks to check, triage or troubleshoot a post in that channel or what a member reported there. Not for the Feedback Inbox (that is /triage-feedback).
---

# /triage-discord-ideas-and-bugs-channel: every new post gets a route

    /triage-discord-ideas-and-bugs-channel              every post still needing triage
    /triage-discord-ideas-and-bugs-channel <who|link>   just that member's post or that message

Members post portal ideas, bug reports and questions in #🐞-portal-ideas-and-bugs, where others can answer
"that already exists" or argue an idea out before it is built.

When Felix names a member or a message, that is the whole run: do not look into, or report on, any other post.

Nothing is filed, changed in production, posted or reacted to before Felix approves it in step 4. Steps 1
to 3 only read.

## 1. Read the posts

    zsh .claude/skills/triage-discord-ideas-and-bugs-channel/discord_posts.zsh        # 60 days back; pass a number for more

It prints each post still needing triage (author, time, text, attachments, its Discord `link`) with its
`discussion`: the replies to it and any thread started on it. A post leaves the list once Fog Bot has
reacted ✅ to it, so one Felix left undecided comes back next run. Felix's own messages and bots' are
never posts.

Read the discussion before forming a view: a member there may already have answered it, or the idea may
have changed shape. A message that only continues the talk about an earlier post (not a reply in
Discord's sense) belongs to that post, not a new one.

## 2. Find out what is true

- **Already in flight?** Search issues and PRs for the subject and for the post's message id, which every
  ticket made from a post carries in its link (`GODEBUG=netdns=cgo gh issue list --state all --search`,
  `gh pr list --state all --search`), and the `-wt` worktrees. A match changes the route to "point at it",
  never a duplicate ticket.
- **A bug report:** run `/mattpocock-skills:diagnosing-bugs` on it. Reproduce against the local stack,
  never production. When the report is about one member's account ("I stopped getting emails"), read what
  production actually holds for them with `zsh ~/Code/brain/bin/prod-read -C <repo> '<snippet>'` (read only
  at the server) before trusting the code or their guess at the cause. The outcome is one line: confirmed
  with the cause, not reproducible, or works as designed. With more than one bug report, give each its own
  subagent; it changes no code and returns that line plus the evidence.
- **An idea:** read the code and the page. Does it already exist under another name? How big is it,
  roughly (size S, M or L in `/create-issue` terms)?
- **A question:** check that any answer already given in the discussion is right.

Before recommending a fix that is a setting or a role, check that the app allows it.

## 3. Pick a route

| Route | When | What happens on a yes |
|---|---|---|
| **Build now** | A confirmed bug or a wanted idea, small enough to start today | `/create-issue`, then `/drive` it in its own agent |
| **File only** | Real and wanted, but not now, or too big for today | `/create-issue` to Backlog |
| **Prod change** | Fixed by a data or settings change in production, no code | Make the change through the app as Felix (never raw SQL), then read it back |
| **Reply only** | Already exists, works as designed, in flight, or needs more from the member | Post the reply |
| **Skip** | Chat, a duplicate of a triaged post, or settled in the discussion | Nothing but the ✅ |

A post has no status. Every route, Skip included, ends with the ✅ in step 5. Turning an idea down is
Felix's call: recommend it, never decide it.

## 4. Ask Felix

One `AskUserQuestion` question per post, four per call at most. Each opens with "Discord post by
<display name>", then two plain sentences, "Issue: ..." (what goes wrong for the member, or what they
want) and "Solution: ..." (the recommended route and why), and nothing more technical than that. The
options are the routes that fit, recommended first and marked, each with its consequence in its
description. Every question also offers a silent route: the work, if any, and the ✅ with no reply.

Put the drafted reply in the question text, in quotes, exactly as it would be posted, with its character
count, and end the question with "or type your own wording". Never put it in an option's `preview`: a
question with previews hides the free text field. The reply follows `~/Code/plfog/felix-persona.md` (a
local file, not in the repo): read it before writing any. Hard rules: 160 characters at most, never the
member's name, buttons and tabs named exactly as the page labels them, every clause true, and no promised
date. It may carry the issue link, since the repo is public.

Felix may answer with "Other" to change the route or rewrite the reply. His wording is the one posted.

## 5. Do what he approved, in order

1. **The work.** The ticket via `/create-issue`, with the post's `link` in its body, which is how step 2
   finds it next time. Build via `/drive` in a fresh agent, one per ticket.
2. **The reply**, if one was approved, posted by Fog Bot as a Discord reply to the post, then the ✅:

       set -a && source ~/Code/plfog/.env && set +a
       API=https://discord.com/api/v10; CH=1583489730220269569
       AUTH="Authorization: Bot $DISCORD_BOT_TOKEN"
       jq -n --arg body "<reply>" --arg id "<post id>" \
         '{content: $body, message_reference: {message_id: $id}, allowed_mentions: {replied_user: false}}' |
         curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' -d @- $API/channels/$CH/messages
       curl -sf -X PUT -H "$AUTH" "$API/channels/$CH/messages/<post id>/reactions/%E2%9C%85/@me"

3. **Proof.** Run `discord_posts.zsh` again: every decided post is gone from it.

A post whose route Felix declined or left unanswered gets nothing posted and no ✅.

## 6. Report

One line per post: `<link> <route>: <what was done>`, with the issue or PR link.
