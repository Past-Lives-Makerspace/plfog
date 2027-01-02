# hub app

The Member Portal: member-facing pages, Admin Tools and the guild staff tools. No models of its own; it reads and writes models from `membership`, `core`, `billing`, `classes` and others.

## Access rule

Not every hub view is `@login_required`. A new view must carry `@login_required` or a permission decorator (`hub.view_as.fog_admin_required`, `events_admin_access_required`), or its docstring must say why it is public or how it checks inline. Current examples:

- Inline checks: `views.member_directory` (login unless the public directory setting is on), `views.user_settings` (a signed out visitor only reaches the tokened notifications link), `council_notes_views` (`hq.access.may_run`, themed 404).
- Public by design: `views.event_detail` and `views.event_ics` ("No login required" so a scanned code opens), `views.event_flyer` (public once published), the Help pages (`views.help_page` and its siblings), `views.event_rsvp_guest`, `wiki_views.hub_wiki_qr` (the `/m/<code>/` sticker route, so a signed out scan reaches login with `?next=`).

Gates to reuse rather than re-derive:

| Helper | Where | Rule |
|--------|-------|------|
| `fog_admin_required` | `hub/view_as.py` | actual admin role; a View As preview neither grants nor revokes |
| `_require_admin` | `hub/views.py` | admin by the effective (View As) role, else 403 |
| `_require_can_edit_guild` | `hub/views.py` | Guild Settings, the guild flyer, QR and donate flyer |
| `_require_can_run_orientation_type`, `_require_can_manage_booking` | `hub/views.py` | orientation QR sheets, bills, bookings and their messages |
| `can_manage_cubbies`, `can_invite_to_guild`, `can_manage_equipment`, `runs_bookings`, `manageable_guilds` | `membership/permissions.py` | cubbies (guild lead, staff, admins), invites, equipment, Manage Bookings |
| `can_fine`, `fining_guilds`, `fining_officers` | `membership/permissions.py` | fines (#1676): the guild's lead, Co-Leads, Secretary and Treasurer, and admins; never Orientors or custom titles, and admins alone with no guild |
| `manageable_orientation_bookings`, `manageable_reservations` | `membership/permissions.py` | queryset forms of the booking gates |
| `runs_member_actions`, `actionable_members` | `membership/permissions.py` | who gets the member Actions menu, and which members they may open it for |
| `runs_hq`, `may_run` | `hq/access.py` | Guild Officers tab and council notes: render by the effective role, act by the actual one |

Rules:

- Lists may pass `honour_preview=True` so an admin previewing as a member sees what that member would; action gates never pass it.
- An invalid save that re-renders a form answers 200, not 4xx: `static/js/hub_boot.js` turns a boosted 4xx into a fresh GET, which drops what was typed.
- URLs that carry no guild (cubby units, cubbies, rentals, waitlist rows) read the guild from the record, so a crafted POST naming another guild's row is refused (403 or 404).

## Layout

- `hub/urls.py` is the source of truth for every route (about 450). Find a view from its URL name there.
- `hub/views.py` (about 12K lines) holds most routes as one flat module with only a few section comments; feature areas that were split out have their own `*_views.py`. Shared helpers in it: `_get_hub_context(request)` (sidebar context) and `_get_member(request)` (the linked `Member`, or None for an unlinked account; views must handle None).
- Templates live in `templates/hub/`; pages extend `templates/hub/base.html`. Template tags: `hub/templatetags/hub_tags.py`, `hub/templatetags/thread_tags.py`.

| Module | Owns |
|--------|------|
| `admin_home.py`, `admin_home_views.py` | Home's Admin tab and its CSV; the Guild Officers CSV |
| `officer_home.py`, `officer_dashboard.py`, `officer_cards.py`, `officer_latest.py` | Home's Guild Officers tab |
| `council_notes_views.py` | Council Meeting notes under `/home/council-notes/` |
| `equipment_access_views.py` | The item manage page's Who Can Reserve tab (#1952): the setting, and adding and removing approved members |
| `council_reminders_views.py` | Council Reminders under `/home/council-reminders/` (`council_secretary_required`) |
| `home.py` | Home's context (`build_home_context`, `HomeBanner`, `UPCOMING_CAP`) |
| `announcement_admin_views.py`, `spotlight_views.py`, `spotlight_forms.py`, `spotlight.py` | Spotlight messages (Home ticker) and the sidebar version card |
| `whats_new_views.py` | What's New modal body and seen writes |
| `search_views.py` | top bar search index JSON (`core.search.index_for`) |
| `guild_tools.py` | Guild Tools (the tools page for guild lead and staff) |
| `guild_invite_views.py` | guild Invite panel and invite banner Join |
| `member_actions.py` | the standard member Actions menu (#1889) on the Member Directory, Manage Members and the guild page's Members tab: `MemberMenu`, its fragment and the guild choice |
| `membership_views.py`, `membership_forms.py` | Manage Memberships under `/manage/memberships/` (#1894): the list, Add New Member, the Edit, Cancel and Restart windows, the Plans tab; the work is `membership/memberships.py` |
| `guild_membership.py` | My Guilds settings tab grid |
| `cubby_views.py`, `cubby_forms.py`, `cubby_staff_views.py`, `cubby_rental_views.py`, `cubby_rental_forms.py`, `cubby_waitlist_views.py` | cubbies: staff manager, Rentals tab, member renting, waitlist |
| `orientations_views.py`, `orientation_bookings.py`, `orientation_discounts.py` | Orientations page, Bookings tab, Discounts tab (the report, its CSV and print page; scope is the Bookings tab's, a preview honoured), QR sheets, orientation bills |
| `equipment_views.py`, `equipment_session_views.py`, `reservation_bookings.py` | equipment directory, reservation cards, Sessions, Reservations Bookings tab |
| `bookings_tab.py`, `manage_bookings.py` | shared Bookings tab pieces; Manage Bookings home |
| `calendar_pages.py`, `calendar_window.py`, `calendar_entries.py`, `hour_grid.py` | list/calendar pages; all calendar date arithmetic lives in `calendar_window.py` |
| `calendar_service.py` | nightly `sync_all_sources` |
| `discord_calendar_posts.py`, `discord_class_posts.py`, `discord_info_post.py`, `discord_commands.py`, `discord_views.py` | Discord posts, slash commands, account linking |
| `reserve_guide.py`, `reserve_views.py` | the guide, Reserve or Create an Event (#1952) under `/reserve/`: what Start offers, its one POST, its day check. Every new event is made there. `EventRoad` picks the form and save of the page that person would have used (`save_guild_event`, `save_calendar_event`, `save_proposal` in `views.py`, which the old addresses still call for a POST), so a change to how an event saves goes in those three, never in the guide. A room is booked with `block_time` by its managers and `reserve` by everyone else. `?reservation=` is Make It an Event; `reservation_bookings.attach_make_event` decides which rows offer it |
| `event_admin_views.py`, `event_lifecycle.py`, `event_exports.py`, `event_media_views.py` | Manage Events, its chips, guest CSV, event composer media |
| `fine_views.py`, `fine_forms.py` | fines (#1676): the form, its live amount and history fragments, the fine's page and photo, and each move, Pay and work instead of paying included, and the violation register (`hub_violation_register`, a card on Admin Tools); rules in `billing/fines.py`. Fine Member in the member Actions menu opens the form, a plain link and never Pick a Guild |
| `feedback_views.py` | admin Feedback inbox |
| `thread_views.py` | edit and delete a thread message |
| `checkout_report.py`, `abandoned_carts.py`, `checkout_views.py` | the Checkout report (#1937): how far people get in the class sign-up form, its CSV and print page; what counts is `classes/checkout_visits.py`. `abandoned_carts.py` (#1951): who reached the payment page and did not pay, read from the cancelled sign-ups |
| `growth.py`, `growth_views.py`, `usage_views.py` | Growth and Usage dashboards |
| `door_code.py`, `door_code_views.py` | Door Code read model and Change save |
| `leadership_views.py`, `location_views.py`, `notification_views.py`, `notification_forms.py` | Leadership Directory, Locations, notification copy admin |
| `permission_setup_views.py`, `staff_onboarding_views.py`, `tutorial.py`, `day_off_views.py` | Get Set Up card, guild staff walkthrough, self serve tutorial, old Days Off redirects |
| `api_token.py` | Settings > API (#1792): an admin's own DRF token; create, replace and revoke post to `user_settings` by `form_id`, the key shows once in that answer |
| `feature_gate.py` | `FeatureGateMiddleware` (#1815): a feature in Admins and chosen people refuses its `Feature.pages` on the members surface through `fog_admin_required`; no other state closes a page. `refusing_feature(request, view_name)` is its answer, and guided tours ask it too, to leave out stops on refused pages (#1954) |
| `view_as.py`, `context_processors.py`, `autosave.py`, `toast.py` | View As preview, `hub_sidebar` context, autosave JSON, HTMX toasts |
| `wiki_views.py` | member wiki; every view `@login_required` except the sticker route, and never gated on the wiki switch |

## Specs

`tests/hub/` (there is no `hub/spec/`). `tests/hub/wiki_views_spec.py:_HOME_QUERY_BUDGET` pins the wiki home's query count.

## Site Settings and its split pages

- `SiteSettingsForm`, `MemberAgreementSettingsForm`, `ManageFeaturesForm`, `ManageCmsForm` (`hub/forms.py`) each own a slice of `SiteConfiguration`. A field belongs to exactly one, because a checkbox a page does not render reads as off on its save; the slices save with `update_fields`.
- Old Site Settings tabs are their own pages (`_MOVED_SETTINGS_TABS`); a GET for an old `?tab=` redirects, and a stale POST is 307'd on by `_moved_settings_post` so it is never read as a settings save.

## Home

- `views.home` (`hub_home`) answers `Cache-Control: private, no-store` (`_private_no_store`) so Back after sign out never shows the Door Code. Sentry's scrubber denylists `door_code` (`plfog/settings.py`).
- `DoorCodeView.for_request` is None unless `request.view_as.is_member`; `can_change` follows `view_as.is_admin`. `SiteConfiguration.set_door_code` stamps who and when only when the code changed.
- Tabs: `views.home_tabs(request)` lists the viewer's tabs (Admin by `_viewing_as_admin`, Guild Officers by `runs_hq`, then My Home); a `?tab=` the viewer lacks, a crafted `?tab=admin` included, falls back to the first. Each tab's context is built only when it is open.
- Upcoming: `_upcoming_items(member)` merges orientation bookings, visible events and class rows, capped at `UPCOMING_CAP`, at a fixed number of queries. The rotator is `static/js/pl-upcoming-queue.js`; it never moves by itself under `prefers-reduced-motion`.
- Spotlight ticker: `HomeBanner.load(now)` reads `Announcement.objects.live(now)`, and Home is the only page that reads them. Every `localStorage` call is wrapped in try, so blocked storage just shows the ticker.
- Council notes are `GuildMeetingNote` rows with `guild` NULL (`GuildMeetingNote.objects.council()`); guild queries go through `guild.meeting_notes` or `guild=` and never include them. `membership.council_notes.save` enqueues `notify_posted` only for a new note.
- Every list on the Admin and Guild Officers tabs is a fixed number of queries.

## Tools page (Admin Tools / Guild Tools)

- `views.tools_page(request)` (a `ToolsPage`) decides the title, flags and sections; the view renders it and `core.search.tool_entries` reads it, so search lists a card exactly when the page shows it. `views._tools_page_title` is also read by `hub_sidebar`, so sidebar, Home quick link and page never disagree.
- `ADMIN_TOOL_SECTIONS` holds `ToolCard`s; sections show cards alphabetically. A new card is a row there plus a `key` branch in `partials/_tool_card.html`, whose `<a>` carries exactly one `data-guidance-target`.
- The Webmaster section is tile visibility only; each page behind it keeps its own gate.
- The guild section's guild comes from `GuildToolsGuilds.for_request`: `?guild=<pk>` only when it names a guild in `manageable_guilds`, so a crafted query never shows another guild's cards.
- An actual admin previewing below admin never gets capability cards from their own standing.

## Shared threads

Every two sided conversation uses `components/thread.html`, `components/thread_composer.html` and `components/thread_script.html` (`core/AGENTS.md`, Shared thread). `?messages=<key>` opens a thread after a redirect, because a boosted redirect drops a `#fragment`.

- Feedback requests (`FeedbackRequest.thread()`), orientation bookings (`hub_orientation_message`; the booking's member, or anyone `_require_can_manage_booking` admits, else 404; a checkout hold has no thread), equipment reservations (`hub_equipment_reservation_message`; access is `reservation_bookings.reservation_thread_side`, else 404), classes (`classes/AGENTS.md`).
- Edit and delete (`hub_thread_message_edit`, `hub_thread_message_delete` in `hub/thread_views.py`): 404 to whoever cannot see the thread (`_SEES`), 403 to anyone else who did not write the message; the author and actual admins may change it (`membership.permissions.can_change_message`, a preview neither grants nor removes). Nothing is sent on either. Kiln reuses these.

## Cubbies

- Staff manager, Rentals and waitlist removal are gated by `can_manage_cubbies` (guild lead, staff, admins); refused is 404 (403 for the unit and cubby edit POSTs).
- Every member rental button reads its rental through `CubbyRental.objects.for_actor`, so anyone but the renter or an admin gets a 404.
- The guild page's Cubbies tab shows only while `Guild.show_cubbies_tab` is on, except that a member with a live rental always gets their Your Cubby cards so they can cancel or fix their card.
- Stripe account link and remove are `fog_admin_required`.

## Reservation cards

`equipment_views.reservation_cards(member, queryset)` is the one definition of a reservation card. `partials/equipment_cards.html` reads the annotation and prefetches it adds, so render that partial only from its output; a bare queryset 500s the page.

## Email Members (the sending feature)

Formerly Announcements; code names (`AnnouncementDraft`, `hub_compose*`, `hub_announcements`) kept that name.

- One visibility rule: `_announcement_rows(request, member)` in `hub/views.py`. A row is visible and actionable exactly when `_compose_audience_forbidden(request, draft.audience_value)` is None (admins see every row).
- That gate answers "may you address this audience?", not "may you compose?". `_compose_audience_refusal` names the audience (`AUDIENCE_REFUSAL`, never `COMPOSE_REFUSAL`), naming a guild or class only when the viewer could already see it. htmx callers check the compose gate first (`COMPOSE_REFUSAL`), then answer an audience refusal with 403 and an error toast.
- A refused Send re-renders the composer at 403 bound only to `_REFUSED_SEND_KEEPS` plus uploads, audience blank, so the refused target's roster is never rendered or carried forward. Every lookup by `draft_pk` goes through `_handled_draft`.
- Send sends once: the confirm sits inside a `components/busy_submit.html` form, and a fresh compose posted again within a minute by the same sender with the same target, body and recipients (`AnnouncementDraft.recent_twin_of`) is refused onto the Sent tab. `send_in_request` counts `send_attempts` up before the fan-out; never touch `send_requested_at` there, which would hand the row to the queue job. A plain saved draft is never a twin.
- Email or Poll is a segmented radio, deliberately not a tab row: `{% tab_picker %}` folds rows on a phone and hid Poll. Poll forms are `EmailPollComposeForm` and `EmailPollQuestionFormSet`; `_send_poll_draft` runs the twin check and the send before `EmailPoll.open`, so a repeat opens nothing.
- Guild leads and All Instructors are admin only audiences. My Past Students (`_teaching_member`) reaches `classes.past_students.past_students(member)` less opt outs; the checklist can be narrowed, never added to; never sent to Discord.
- The past students stop link: which instructor is never read from the email's text. `core.email_prefs.StopLink` rides on the message and only its placeholder is filled (`finalize_stop_link`). `classes:stop_past_student_emails` shows only a Stop button on GET, so link scanners stop nothing.
- Add people: a guild send saves everyone added to the guild's mailing list (`Guild.remember_announcement_recipients`); a class send saves nothing, and a draft save never does. Addresses are vetted by `classify_announcement_additions`.

## What's New and the Spotlight

- Everything is read through `core.whats_new.whats_new_for(request)`, one object per request. `hub_sidebar` hands `whats_new_unopened` to every page as a `SimpleLazyObject`, so only a page that reads it pays the roles query.
- `hub_whats_new` is for members only as `hub.spotlight.sees_spotlight` has it; a Guest preview is sent Home and never has the real member's seen list written. A `?feature=` key not registered in `core/guidance.py` is a 404.
- `static/js/guidance.js` posts `hub_whats_new_seen` on a click inside anything holding a New! badge.

## Other entry points worth knowing

- `views.event_rsvp_guest` (`hub_event_rsvp_guest`): POST only, no login; `core.abuse_limits.client_rate_key` caps an address at 10 an hour and 30 a day; the `website` honeypot answers like success and writes nothing.
- Orientation prices: templates read `{% with price=sec|price_at:slot %}` (`hub_tags.price_at`, a section of `_orientation_sections`; `sec|price_at:None` for a custom time), never the type's price, for a slot, window or custom time; `hub/partials/_price_terms_fields.html` with `static/js/price_terms.js` is the one Price for these times control (#1856). A member's first orientation discount shows as one chip by the regular price (`_first_orientation_chip.html`, from `section["first_price"]`), set by `views.offer_first_discount` only where the member could use it; the confirm steps and custom time forms say it in `_orientation_price_line.html`. Every booking form posts `quote`; the guild page's custom form posts the picked type's. In the type editors First orientation discount shows only with a price above $0 (`_orientation_type_pricing_fields.html`); a hidden control is disabled, and `OrientationTypeForm._clean_first_discount` keeps what is stored for anything not posted.
- Orientation bills (`hub_orientation_bill` and siblings): the member's own page, another member gets a 404, a GET never reaches Stripe; Pay is POST only; resend and cancel are gated by `_require_can_run_orientation_type`.
- `hub_profile_settings` (`/settings/profile/`) is only a redirect to `hub_user_settings` (`/settings/`), the tabbed settings page.

## Forms (hub/forms.py)

Not exhaustive; read the module.

- `VotePreferenceForm`: three guild choices (`guild_1st`, `guild_2nd`, `guild_3rd`).
- `ProfileSettingsForm`: the member's profile fields on User Settings.
- `BetaFeedbackForm`: `form.submit(user=user)` saves a `core.models.FeedbackRequest` and emails the Webmasters.
- `ThreadMessageForm` (any shared thread), `FeedbackCommentForm`, `FeedbackRequestAdminForm`, `FeedbackResolveForm`.
- `SiteSettingsForm` and its slice siblings: see Site Settings above.
- Self service tab entries use `billing.forms.TabItemForm` with `context="member_tab_page"`.

## Calendar sync and the Google echo

`hub/calendar_service.py`'s nightly `sync_all_sources` runs the guild feeds, the general `CalendarFeed`s, the Discord Scheduled Events mirror, then `sync_local_class_events`. FOG pushes to the same Google calendars the general feeds re-import, so `pushed_google_uids()` (every pushed `CommunityEvent` and `ClassSession` iCal UID) is the one rule for the echo: the feed import skips them, `_purge_echoed_feed_events` deletes them, the Discord mirror and `hub/discord_calendar_posts.py` exclude them, and the Calendar page and ICS export leave them out. The mirror reads only `source=general` rows, so a pushed class date never becomes a Discord scheduled event. A guild's own feed (`source=guild`) shows only on that guild's calendar tab: the Calendar grid, its Events tab, the #calendar digest and announcer, and the combined ICS read `CalendarEvent.objects.on_shared_calendar()`, which leaves those rows out (#1719). `sync_local_class_events` then runs `classes.tasks.reconcile_class_google_events` (`classes/AGENTS.md`, Google Calendar).
