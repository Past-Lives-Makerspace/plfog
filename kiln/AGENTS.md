# kiln app

Kiln tickets for the Ceramics Guild. A maker files one ticket per piece (or set of identical pieces) with photos and the guild's questions; the crew loads, unloads and tells them it is ready.

## Who

Every rule lives in `kiln/access.py`.

- The kiln guild is found by `settings.KILN_GUILD_SLUG` (`ceramics-guild`). Never hard code a pk.
- **Crew**: the guild's `guild_lead` plus its `GuildStaffMembership` rows (`is_crew`). Crew notifications (`Recipients.KILN_CREW`), the `staff` maker type and the crew row on the settings page follow `is_crew` alone.
- **Site admins** (`is_fog_admin`) reach every crew screen, switch or no switch, through `can_run_kiln` (read by `crew_required`, `can_reach_kiln` and the views' crew branches). They are not crew: no crew notifications, no staff maker type.
- **Makers**: any member the portal admits plus any **guest** account. A guest reaches `/kiln/` only: `core.middleware.MemberLockoutMiddleware` sends every other members page to `kiln:mine`, and `AdminRedirectAccountAdapter.pre_login` lets a guest sign in. Former and suspended stay out. A guest's sidebar is Kiln Tickets and Sign out (`KilnNav.guest_only`).
- **Kiln station** (#1659): a dummy account (`Member.shared_device`, set on the member edit page's Password Sign In) is a shared iPad. `kiln.access.Station` keeps whose piece it is filing in the session (`kiln-station`: the maker's pk and the tickets started for them), never in a form field. `kiln:mine` on a station is "Whose piece is this?" (`kiln/station.html`, `StationMakerForm`): a member picked by public name (the shared picker, never a legal name or email), or an email that finds its account or, pressed twice, makes a guest one (`core.services.guest_account.guest_user_for_email`, even under invite only). Opening it changes nothing (a GET can be a prefetch); `kiln:station` chooses, replacing any earlier choice, `kiln:station_clear` is Start Over. `ticket_new`, `ticket_edit` and `ticket_photo_add` take the maker from `Station.filing_for()`, and on a station edit only `Station.tickets` (the ones started under the choice). A save or submit forgets the choice and lands on the start. The dummy owns no ticket, so every other kiln read shows it nothing.
- **Launch switch** `SiteConfiguration.kiln_tickets_open` (off by default). Off: only crew and admins reach `/kiln/` (`kiln_open_required` 404s everyone else) and guests are locked out (`guest_may_use_kiln`).
- **Where it lives**: a tab on the Ceramics Guild page (`?tab=kiln`, `kiln_home_url`), not a sidebar entry. `kiln.services.guild_kiln_home` returns None, before any query, on every other guild. The tab renders `kiln/partials/_guild_tab.html`. `kiln:mine` redirects everyone but a guest to the tab (keeping `?older=1`).

## Models

| Model | Notes |
|-------|-------|
| `ClayOption`, `GlazeOption` | The guild's lists. Archived (`archived_at`), never deleted; active names unique. |
| `KilnTicket` | `status`: draft, submitted ("In the queue"), loaded ("In the kiln"), fired ("Ready for pickup", `fired_at`). `firing` set on load, cleared on return to queue. `objects.visible_to(member, crew=...)` is who may open it. `maker_type` is snapshotted on every save. `missing_for_submit` is the one list Submit refuses for; `automatic_flags` / `sync_automatic_flags` are the flag rules. |
| `KilnTicketPhoto` | `image` (gallery) and `tile` (480px) from one upload via `kiln.models.store_photo`, the one resize path for every kiln photo. Exactly one cover while photos exist (`add_photo`, `remove_photo`, `set_cover`). |
| `KilnFlag` | Automatic flags have no `added_by`, one per kind per ticket, shown to the maker as `MAKER_NOTES`. Crew flags are `MANUAL` with a `note`; the maker never sees them (`maker_flags` vs `crew_flags`). `clear(by)` keeps the first clear. |
| `KilnFiring` | One load: `firing_type`, `number` (one unique sequence across bisque and glaze), loaded and unloaded by/at (unload set once). |
| `KilnReply` | Ticket thread. An unload note is a reply with `firing`, `what_happened`, `outcome` (a check constraint keeps the three together); it is the exception record the timeline, thread tag and Kiln Log read. Optional one photo (`attach_photo`, `has_photo`). `edit` stamps `edited_at`; `remove` deletes an ordinary message but only blanks an unload note (`removed_at`). |

## Rules

- **Submit** refuses only: no photo, no firing type, no clay (Other needs a name), a missing Cone 6 confirmation, a ticked glaze kind's missing follow-up text. Every other answer only flags.
- Saving drops the answers of the branch the maker left (`drop_inapplicable_answers`).
- A ticket is editable until loaded. Saving one already in the queue is checked like Submit and re-runs automatic flags; a flag still raised keeps its cleared state.
- "Make another like this" is `kiln:new?from=<pk>` (`copy_initial`: every answer but photos and Cone 6 confirmations). Nothing is written until save.
- **Ticket form**: one form, several submit buttons (`action` = draft, submit, `cover:<pk>`, `remove:<pk>`), not boosted. Photos upload one at a time as picked (`static/js/kiln_ticket_form.js`, shrunk on the phone by `static/js/kiln_photo_shrink.js`) to `kiln:photo_add` (`add_ticket_photo`, same row lock and editable check as `save_ticket`). On a new ticket `kiln:photo_new` starts a draft; a hidden `new_token` maps in the session (`kiln-new-<token>`) to that draft, so retries and Save never make a second ticket. Save and Submit are blocked while an upload runs. The server checks (`PHOTO_CHECKS`) and resizes every upload.
- **Loading** (`load_kiln`): one transaction locks every ticked ticket (`select_for_update`) before reading, loads only those still queued and of the firing's type, and makes a firing only if something goes in. Makers are not notified. `save_ticket` takes the same lock and raises `TicketNotEditable` after a load, so an edit never writes the queue status back.
- **Partial load**: a 2+ piece tile asks how many go in (`pieces-<pk>`, `pieces-of-<pk>`). `LoadKilnForm` refuses a number outside 1 to the count shown. Fewer than the current pieces splits it (`KilnTicket.split_off`): the original keeps its number, photos, messages and flags and goes in; the rest become a new queued ticket with every answer, open flags, copied photo files and the original `submitted_at` (`LoadSplit` toast). Copied files are removed if the load fails. Nobody is told.
- **Unloading** (`unload_kiln`): locks the firing first and refuses one already unloaded (`FiringAlreadyUnloaded`, nothing written or sent), then locks its tickets. Ticked pieces are fired; an unticked one needs what happened, a note and an outcome (`UnloadForm`) and returns to the queue with its original `submitted_at`. Unload notes are replies and do **not** emit `kiln.crew_replied`. `BACK_QUIETLY` (a form value, never a `KilnReply.Outcome`) returns the piece with no reply and no notice to its maker.
- **Ready for pickup** (`kiln.ready_for_pickup`, `SINGLE_USER`, guests included): sent after commit, **one per maker per firing** (`period=firing-<pk>`), covering fired and returned pieces (`PickupNotice`). The unloading crew member is not told about their own pieces.
- **Replies** (`post_reply`): crew message emits `kiln.crew_replied` to the maker; maker message emits `kiln.maker_replied` to `Recipients.KILN_CREW` minus the author. No Discord. The settings row shows to crew alone (`_StaffProfile.is_kiln_crew`) so the page equals the send path.
- **Reply photos**: optional, one per crew message or unload note (`ReplyForm(takes_photo=True)`, `kiln/partials/_photo_pick.html`, `static/js/kiln_photo_pick.js`). The maker's box has no photo field and `post_reply` refuses a photo from the ticket's maker. Files are written before the rows and removed if the save or unload fails. A refused message keeps its text via the session (`kiln-unsent-<pk>`). Emails never carry the image.
- **Editing and deleting a message**: `kiln:reply_edit` / `kiln:reply_delete` reuse `hub.thread_views.edit_message` / `delete_message`. Author or site admin only on a ticket they can open (404 otherwise, 403 for others). Nobody is told; the bell row (`KilnReply.notice_period`) is updated.
- **Deleting a ticket** (`delete_ticket`): any status; the maker on their own, crew and site admins (`can_run_kiln`) on any; GET deletes nothing. Locks the row, then `delete_with_photos` removes photos, flags and replies, deleting files after commit. Firings are kept. Deleting someone else's ticket needs a note (`DeleteTicketForm`) and sends `kiln.ticket_deleted` to the maker. Saving a deleted ticket raises `TicketDeleted`, never re-creates it.
- Photos open in the shared viewer (`{% photo_viewer %}`); on Load and Unload a tap ticks the row, so `components/photo_zoom.html` is the button.
- **Kiln Use Overview** (`kiln.use_report_monthly` to `Recipients.KILN_CREW`): `send_kiln_use_report`, daily ScheduledJob "Kiln use report", sends only on the 1st (`--force` otherwise) for the previous Portland month (`membership.wiki_guild.previous_month_window`). Nothing sent when no firing was unloaded. Sends whether or not `kiln_tickets_open` is on. A failed send raises `CommandError`. Runs count by `KilnFiring.unloaded_at`, pieces by `KilnTicket.fired_at`; use is `KilnTicket.kiln_use` (cubic inches, None with a blank size). A piece counts its whole use under each of its glazes.
- **Reports** (`kiln:reports`, `kiln:reports_csv`, `kiln:reports_print`; `crew_required`): `KilnReportForm` (`core.forms.ReportPeriodForm`) reads `month` or `start`/`end`, default last Portland month. `kiln_use_period` feeds page, CSV, print and email so they never disagree. Follows the Report Pages standard in FRONTEND.md from its shared pieces (`core/reports.py`, `templates/components/report/`); `KilnUseReport` is a `ReportPeriod`, and `kiln.reports.kiln_report_page` arranges the figures. CSV in `kiln/exports.py`. Nothing is stored.
- Crew list pages keep queries flat (`tests/kiln/query_counts_spec.py`): prefetch `primary_emails`.
- `member_name` is a person's name, or their email when none is on file (guests).

## Views and URLs

All in `kiln/urls.py` under `/kiln/`.

| URL name | Who |
|----------|-----|
| `kiln:mine` | Guest's My Tickets; a station's "Whose piece is this?"; everyone else redirected to the guild tab |
| `kiln:station`, `kiln:station_clear` | POST; a kiln station only (404 otherwise) |
| `kiln:new` (`?from=<pk>`), `kiln:edit`, `kiln:detail` | Maker on own ticket; crew open any (`ticket_detail_crew.html`) |
| `kiln:photo_add`, `kiln:photo_new` | POST, JSON; 400 refused photo, 409 loaded or deleted ticket |
| `kiln:reply`, `kiln:reply_edit`, `kiln:reply_delete` | Maker on own, crew on any |
| `kiln:delete` | POST; maker on own, crew and admins on any with a note |
| `kiln:flag_add`, `kiln:flag_clear` | Crew |
| `kiln:load` (`?type=`), `kiln:unload_list`, `kiln:unload`, `kiln:log` (`?older=1`), `kiln:firing` | Crew |
| `kiln:reports`, `kiln:reports_csv`, `kiln:reports_print` | Crew |
| `kiln:lists`, `kiln:list_add`, `kiln:list_rename`, `kiln:list_archive`, `kiln:list_restore` | Crew (htmx swaps the card) |

Templates in `templates/kiln/`, styles `static/css/kiln-tickets.css`. Specs in `tests/kiln/`; browser flows in `tests/e2e/kiln_*_spec.py`.
