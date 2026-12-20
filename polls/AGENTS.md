# polls app

Two kinds of poll. **Polls**: one question, site wide on Home or a guild's on its guild page's Polls tab; never in the Spotlight. None are posted since #1764; the rows stay for their votes and any still open. **Email polls**: up to ten questions sent from Email Members; every New Poll (a guild page, Admin Tools > Polls, Home) opens that composer on Poll.

## Polls (`polls/models.py`)

| Model | Notes |
|---|---|
| `Poll` | question, opens_at, closes_at, created_by, guild (nullable, `CASCADE`; blank is site wide), allows_write_in. Open exactly while `opens_at <= now < closes_at`; `close(now)` is Close now. |
| `PollChoice` | poll, text, position; unique per poll and position. |
| `PollVote` | poll, choice (nullable), write_in, anonymous, member. One per member and poll (`pollvote_one_per_member`); exactly one of choice and write_in (`pollvote_choice_xor_write_in`). `save` refuses a choice from another poll. |

- Nothing creates a `Poll` since #1764 (`Poll.post`, `NewPollForm` and both composers are gone); specs build one with `tests.polls.factories.posted_poll`.
- `vote(member, now, choice_pk=None, write_in="", anonymous=True)` is **the only way a vote is cast**: exactly one of a pick and a written answer (only where `allows_write_in`, at most 120 characters). Raises the `VoteRefusedError` family (`NotAVoterError`, `PollClosedError`, `InvalidAnswerError`, `AlreadyVotedError`); the constraint race becomes `AlreadyVotedError`.
- `results()` is the tally, percents over every vote including written ones.
- `can_vote(member)` is `hub.spotlight.sees_spotlight`: not a guest or former member.
- **Anonymity**: `WrittenAnswer.from_vote` is the only place an author is named, and only for a non-anonymous vote, so an anonymous author never reaches a template or response. Picked answers are counts only. `polls.forms.WriteInForm` (rendered by `polls_tags.write_in_form`) carries a hidden `shown` marker; a post without it counts as anonymous.
- `PollCard` is one poll as one member sees it; `PollCard.open_for(member, now)` is Home's card (site wide only). `GuildPolls.load(guild, member, now, is_sender=)` is a guild's Polls tab: the old `open` and `past` cards and the guild's email polls as `email_open` (closing soonest first) and `email_past` (falsy when none).

## Email polls

An `membership.AnnouncementDraft` with `kind` Poll holds title, audience, sender, `send_email` and the queue; `EmailPoll` hangs off it. Never touches `Poll`.

| Model | Notes |
|---|---|
| `EmailPoll` | draft (one-to-one, `related_name="poll"`), intro, run_days (`RunLength`), remind_days_before (`ReminderLead`; `emailpoll_remind_in_run`), audience_only, public_results, opens_at / closes_at / remind_at (set by `open(now)`), reminder_sent_at, results_drafted_at. |
| `EmailPollQuestion` | text (200), kind (`QuestionKind`: Open-ended, Pick one, Pick any). |
| `EmailPollOption` | 2 to 4 per pick question; at most one `is_write_in`, stored last (`emailpollopt_one_write_in`). |
| `EmailPollRecipient` | Who it was sent to, recorded at open: a member, or a guild mailing list address in `email` (#1764), exactly one (`emailpollrcpt_member_xor_email`); once per poll and member (`emailpollrcpt_member_once`) or address (`emailpollrcpt_email_once`). |
| `EmailPollResponse` / `EmailPollAnswer` | One response per poll and member, or poll and address (the same three constraints, `emailpollresp_*`); `name` is the member's name or the address; answers per option or text (`emailpollans_open_has_text`). |

- **Recipients**: `AnnouncementDraft.poll_recipient_ids()` (accounts the same email reaches; email-only addresses left out; a Guild leads poll adds Active admins via `_admin_user_ids`). `open(now)` records them in the same transaction (`record_recipients`, idempotent) and keeps the first window on a repeat. `deliver()` emails only the recorded recipients, never recomputing.
- **Answering**: `EmailPoll.answer(member, answers, now)` is **the one writer**: replaces the member's answers under a row lock; each pick question answered, Pick one exactly one, open-ended may be blank, but a submission that answers nothing is refused (`NO_ANSWERS`). Bad input is `AnswerRefusedError`, never a 500. A picked write-in needs 1 to 120 characters of text (`_write_in_text`); text for an unpicked write-in is dropped. `answer_refusal(member, now)` returns `POLL_CLOSED` or `DIFFERENT_GROUP`.
- **Email link token**: `make_answer_token(member)` signs with its own salt; `EmailPoll.read_answer_token(token, now)` raises `BadPollLinkError` (`BAD_LINK`, `POLL_CLOSED`) for a tampered token, a non-recipient or a closed poll. **It names who answers; it never signs anyone in.**
- **Mailing list addresses** (#1764 part 2): a guild poll with its email on also goes to the guild's mailing list addresses (`AnnouncementDraft.poll_recipient_emails()`: the saved checklist, else the whole list), recorded at `open` by `record_addresses`, which leaves out an address a member recipient's account uses. `deliver()` and `remind()` email each through `_email_addresses` (`emit` with `email_to`, no account, ledger by address), with its own link from `make_address_token(email)`: its own salt, signing the poll and the address only, never signing anyone in. `polls:email_poll_address_link` answers as the address (`answer(email=...)`, `answers_of(None, email=...)`, `address_refusal`) until close; `EmailPollPage.for_address` shows it the totals only while results are public. The reminder skips an address that answered or left the mailing list, and member lookups filter `member__isnull=False` (a NULL in `NOT IN` would drop every member). Results, the Responses table, written answers and write-in text name an address by itself only for the poll's senders and admins (`sees_addresses`, passed to `results(show_addresses=...)`); every other Full viewer, such as a member who answered, reads `MAILING_LIST_GUEST` ("Mailing list guest"), and Totals viewers see no names at all. The results draft's checklist carries the addresses in `custom`. The undo of `0007` runs in `0008`, its own migration, so PostgreSQL's deferred foreign key checks fire before `member` turns NOT NULL again.
- **Results**: `results_level(member, is_sender)` is `ResultsLevel` Full for a sender and admins, and for anyone who answered while results are not public; Totals for any other signed in member while `public_results`; else None. `EmailPollResults.totals(poll)` reads pick counts only, never a member or text, so a Totals page carries no names.
- **Sending**: `AnnouncementDraft.send()` on a poll runs `_send_poll`: `open`, `deliver()`, period `email_poll:<pk>:live`. One `polls.email_poll_live` per person (email only, `polls/emails/email_poll_live.html`), skipping anyone with the `site_announcement` email off (`_announcement_email_off`). Nothing when `send_email` is off. Never push, Discord or bell. Repeat-send guards `sending_in_request` and `recent_twin` sit in front of `open()`.
- **Reminder**: `send_email_poll_reminders` (every 15 minutes, switchable on Automations) runs `send_due_poll_reminders(now)`: claims each poll in `reminders_due` on `reminder_sent_at`, then `remind()` sends `polls.email_poll_reminder` to recipients with no response (period `email_poll:<pk>:reminder`) regardless of `send_email`. A failed send gives the claim back and fails the run.
- **Results draft**: `draft_email_poll_results` (every 15 minutes) runs `draft_due_poll_results`, claiming each closed poll once on `results_drafted_at` and calling `create_results_draft()`: an Email draft "Results: <title>" whose checklist is exactly the recorded recipients, with `AnnouncementDraft.results_of_poll` back (`annodraft_one_results_draft`). It sends to `results_recipient_ids`. The chart (`results_email_html()`, `polls/emails/_results_chart.html`, totals only) never goes through the body sanitizer.
- Home's Needs Attention reads `EmailPollQuerySet.awaiting_answer(member, now)`.
- **Lists** (#1764): `EmailPollRow.for_poll(poll, member, now, is_sender=)` is one poll in a list, its one button a `RowAction` (Answer while the member may and has not, else View Results when `results_level` allows, else nothing) and "N of M answered" for a sender. It reads the `with_viewer(member)` annotations (`answered`, `received`, `question_count`; plus `with_counts()` for a sender), so a list costs one query. `EmailPollRow.home_for` is Home's Poll block (the open poll to Everyone closing soonest; an old open poll wins). `past_polls_page` pages a union of closed old polls and `on_past_polls` (closed polls to Everyone or a guild) by `closes_at`, then loads that page's rows only.
- **Test send** (#1764 AC7): `PollDraft.send_test(to=, first_name=, now=)` renders the go-live email from the unsaved composer to the sender; its link carries `TEST_LINK_TOKEN`, which `email_poll_link` answers with a This Was a Test page. Send poll lands on `answer_path` (`hub.views._send_poll_draft`).

## Views (`polls/urls.py`, at `/polls/`, members host only via `MEMBER_ONLY_PATH_PREFIXES`)

| URL name | What |
|---|---|
| `polls:index` | Past Polls: old polls and closed email polls to Everyone or a guild (`past_polls_page`), ten a page; 403 for an account that cannot vote. |
| `polls:vote` | POST. HTMX answers the card (`polls/partials/_poll_card.html`, `variant` "", "home" or "guild"); a plain post redirects to `next` (ours only), else Home. |
| `polls:admin`, `polls:admin_poll`, `polls:admin_close` | Admin Tools > Polls (`@fog_admin_required`): New Poll (the composer on Poll to Everyone), an old site wide poll still open with Close now, and the past old ones. |
| `polls:guild_close` | `membership.permissions.can_edit_guild` (lead, staff, admins) or 403; another guild's poll is 404. |
| `polls:email_poll` | Signed in page (`polls/ask.html`): a draft is 404; an outsider sees only "This poll was sent to a different group."; a refused post re-renders at 200. |
| `polls:email_poll_link` | The emailed link: answers as the token's member with no sign in and no session; GET writes nothing. Bad token 400, closed poll 200, the test token 200, all on `polls/ask_bad_link.html`. |
| `polls:mine` | Every email poll sent to the member. |

## Where polls show

- Home (`hub.home.build_home_context`, `home_poll`, `home_email_poll`): only while a poll to everyone is open, plus an admin's New Poll (a slim block when none is open); nothing for a member otherwise.
- A guild's page (`hub.views.guild_detail`, `show_polls_tab`): `?tab=polls` when the guild has a poll of either kind or the viewer may send one; New Poll on the tab and beside the Announcements section's Email Members.
- **Never the Spotlight** (`tests/hub/spotlight_member_spec.py`, `tests/hub/home_poll_spec.py`).

Specs in `tests/polls/`. Templates in `templates/polls/`; styles `static/css/polls.css`.

Site wide and guild polls send no email, push, Discord post or bell, and no page shows who picked what. A written answer shows its author only when they chose to be named.
