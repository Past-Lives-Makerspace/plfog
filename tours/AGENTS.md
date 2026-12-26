# tours app

Facility tours, booked on tours.pastlives.space, at the lobby kiosk, or added by a guide. Not the in-app guided tours (`core/tours.py`, `core.models.TourState`, `hub.forms.TourSettingsForm`, `?tour=`, `static/js/pl_tour.js`); nothing here touches or reuses those names. Members' pages mount at `/facility-tours/` (in `MEMBER_ONLY_PATH_PREFIXES`), never `/tours/` (hub's guided tours).

## Who

- **Two tiers.** Limited Tour Guide is `AdminCapability.Capability.TOUR_GUIDE` (`LIMITED_TOUR_GUIDE_TITLE` on the Permissions tab). **Full Tour Guide** (`FULL_TOUR_GUIDE`) is granted by an admin only and always brings Limited (`AdminCapability.with_implied`).
- **Filters (`tours/models.py`).** `guide_filter`: active Full holders, no admin or superuser clause. Only they are offered to visitors and receive hand offs, trades and Priority Hours. `tour_staff_filter`: either tier, admins, superusers (note bells, the Upcoming guide filter). `tour_guide_filter`: either tier, never an admin without a grant; the kiosk walk in's guide select and I'm Giving This Tour.
- **Gates.** `hub.view_as.tour_guide_access_required` (Tour Guides and admins, by the actual role): anyone else's GET goes to Give Tours (`tours:give`), never a 403; POSTs stay 403. `fog_admin_required` for Settings, the kiosk key and Priority Hours. Google Calendar views open to anyone with a My Hours page (`has_hours_access`).
- **Tour hours** are for Full Tour Guides and admins. `tours.views._target_guide` decides whose hours a request touches: blank or the viewer's own pk is the viewer, who must be Full or an admin (403 `LIMITED_HOURS_REFUSAL`); another pk is an admin's choice only (403 for a guide, before any form is read) and must pass `guide_filter` or already have hours (404). A Limited guide sees a card on My Hours (`hours.views.limited_guides_see_card`).
- **Acting on a booking.** `_may_act`: the booking's own guide, or an admin (403 otherwise, crafted POST or not). Every other row is Notes only and never renders the visitor's email or phone (`can_see_contact`). Edit Time moves a tour among its own guide's times only (`_destination_guide`, 403 for another guide); a tour reaches another guide only by a trade they accept. `offer_trade` refuses a `to` without Full; `offer_take` a taker without Full.
- **Only the tour's own guide confirms or declines a request**, admins included (`_request_for_its_guide`, 403): the explicit exception to admins seeing and doing everything. Likewise only the trade's answerer accepts it (`answer_trade` raises `NotYourTradeError`, admins included).
- **Give Tours** (`tour_give`, `tours/give.html`): the pitch and tutorial; Become a Tour Guide (`tour_become_guide`) grants Limited through `tours.setup.become_tour_guide` (the admin grant's path, `self_serve=True`). While `BECOME_GUIDE_OPEN` is False the button is replaced and a POST grants nothing (`BECOME_GUIDE_PAUSED_MESSAGE`). Revoking is an admin's Permissions tab toggle.

## Models

| Model | One line |
|-------|----------|
| `FacilityTourSettings` | Singleton `load()`: accepting bookings, horizon, default notice (for guides with none; never a floor), defaults, kiosk key (`rotate_kiosk_key`), follow up hours (null is off), `follow_up_auto_since`. |
| `TourHours` | One guide's window, weekly or one `date` (`weekday` must match, `ck_tourhours_date_weekday`), `tour_minutes`, `seats`; `carve_spans`, `overlaps`, `posted_order`. Follows its `hours.Hours` set. |
| `TourDayOff` | A run of days off; offers nothing those days, booked tours stay. Mirrors into `hours.DayOff`. |
| `TourGuideSettings` | Per guide: `min_notice_minutes` (blank is the house default), `confirm_mode` (`automatic` default, or `first`). No row means automatic. `min_notice_hours` is unread. |
| `TourPriorityHours` | Admin set window where one guide gets an unclaimed time first; offers nothing on its own (`tours/priority.py` words it). |
| `TourLapse` | Skip this guide for this visitor email for `LAPSE_SKIP_DAYS` after a lapse or unplaced decline (`objects.guides_to_skip`). |
| `TourCalendarConnection` | A guide's Google Calendar: encrypted tokens, chosen calendar, connected or broken. |
| `CalendarBusySpan`, `TourCalendarSync`, `TourCalendarCleanup` | Cached busy times (`hours.busy` reads them); where a booking's event lives and whether it is due; an event to delete that no booking points at. |
| `TourBookingNote` | Staff note thread on a booking (`core.threads`, `THREAD_KIND = "tour"`); `sent_to_visitor` also emails the visitor. |
| `TourBooking` | One party on one guide's tour: visitor and answers (`guest_answers`), `status` (pending = request), `cancel_reason` (visitor, staff, declined, lapsed, taken; blank on an old cancel with no record, #1885), `self_serve_token`, `sequence` (ICS), `source`, open proposal and trade, follow up and missed-you claims. |

## Availability (`tours/availability.py`)

- **Never stored:** carved on every read, no nightly job.
- `open_tours`, `open_tour_at`, `tour_at` (booking and a visitor's reschedule go through it, so a posted key's guide is only a hint), `hand_off_tour`, `skip_guides`. `OpenTour.key` is `<guide pk>-<UTC start>`, read back by `parse_tour_key`.
- Subtracted: the guide's busy time (`hours.busy.busy_spans`), past the horizon, already started, full (unless `include_full`), and for visitors Google busy spans and the guide's own notice (`_WebsiteRules`, `TourGuideSettings.website_rules_by_guide`). Staff (`staff=True`) ignore both; the kiosk (`guide_notice=False`) ignores notice only.
- **One tour at a time.** Every booking holding seats claims its tour (`_Booked`); later parties join it until full, and any other guide's tour overlapping it, even partly, is not offered, to staff either. Visitors see each time once (`_one_per_time`): the booked tour; else a guide whose Priority Hours hold it; else fewest upcoming tours (`upcoming_tours_by_guide`, requests count); `posted_order` breaks ties. `moving` excludes the booking being moved.
- **Confirm First on the website:** a Confirm First guide's tour with no confirmed party is not offered under `CONFIRM_FIRST_NOTICE_HOURS`, so every request gets at least `ANSWER_WITHIN_HOURS` to answer.
- **Every instant is compared and keyed in UTC.** A fall-back-night local datetime never equals its UTC instant (PEP 495 `fold`). Specs reading `.date()` or `.hour` must go through `timezone.localtime` first.
- Availability never reads `accepting_bookings`; the booking page decides what a closed site shows, and staff keep moving tours while closed.
- **Known limit.** A booking matches its tour by `(guide, starts_at)` only; after a guide changes a row's length or start, a booking off the new grid holds no carved seats but still lists on Upcoming and Past.

## Locks

- **Every booking, visitor reschedule and accepted proposal** runs in `transaction.atomic()` with `lock=True`: `availability.lock_bookings` (`SELECT ... FOR UPDATE` on the Tour Settings row; `RuntimeError` outside a transaction), then `hours.follow.lock_person(guide pk)`, the person lock every orientation booking also takes. Moves and cancels lock the booking row first.
- **Hours saves** live in the `hours` app: `hours/views.py` takes `hours.follow.lock_person(member_id)` (`FOR NO KEY UPDATE`, so it never deadlocks a booking's insert) around `hours.edit.HoursEdit`. One guide's tour rows never overlap: `HoursEdit._check_tours`.
- PostgreSQL races: `tests/tours/booking_spec.py`, `tests/tours/one_guide_per_hour_spec.py`.

## Booking services (`tours/booking.py`)

- **Visitor:** `book_tour`, `reschedule_tour`, `cancel_tour_by_visitor`. Errors: `TourFullError`, `TourUnavailableError`, `TourLockedError(reason)`, `TourAlreadyBookedError` (a repeat within `REPEAT_WINDOW`, never showing the booking). No account is created: `claim_tours` links it later at sign in or email confirmation (`tours/claims.py`, verified emails only).
- **After commit:** `_after_commit` registers robust callbacks for `notify.announce` and `tours.signals.tour_booking_changed` (changes listed in `tours/signals.py`); Google sync connects to that signal in `ToursConfig.ready`.
- **Activity log:** `tours.activity.log_tour_change` runs inside the service's transaction, so a rollback logs nothing.
- **Confirm First.** A website booking on a Confirm First guide is `pending` (holds seats); the kiosk always books. A tour already holding a Booked or Attended party (`CONFIRMED_PARTY`) books new parties at once whatever the mode. To the visitor a request reads as booked, naming no guide. `confirm_tour_request` books every request waiting on that tour. `decline_tour_request` first hands off to a free Confirm Automatically guide (`hand_off_tour(..., automatic_only=True)`); else cancels and records a `TourLapse`. `TourBooking.confirm_by` is the earlier of `CONFIRM_WITHIN_HOURS` after `requested_at` and `CONFIRM_BEFORE_HOURS` before the start; `book_tour` queues `tours.tasks.lapse_tour_request` for it via `core.tasks.enqueue_at_on_commit` (no polling job). `lapse_request` hands off or cancels. No Google event, reminder or kiosk check in until confirmed; an unanswered request whose start passes is in neither tab.
- **Legacy shared requests** (one request across several guides' rows) stay answerable (`_lock_group`, `gather_notes`); nothing creates new ones.
- **Staff:** `propose_tour_time` never moves a booking; it emails the visitor a proposal (`notify.send_proposal_email`) and `answer_tour_proposal` applies their answer. `cancel_tour_by_staff` ignores cutoff, notice and `accepting_bookings`; a cancelled or started booking raises `TourLockedError`. `mark_tour_outcome` sets attended or no show on a started tour; attended stamps `UserProfile.completed_tour_at` only when empty, and correcting to no show clears it only when it equals this tour's start. Trades: `offer_trade`, `offer_take`, `answer_trade`, `withdraw_trade` (`_move` drops any open trade or proposal).
- **Walk in and Add a Tour:** `walk_in_tour` (kiosk: starts now, checked in, no visitor email or Google seam) and `add_tour` (any date, no hours or seats check). `give_tour` lets any Tour Guide take a guideless booked tour. A tour with no email gets no follow up and no visitor email.

## Public site and kiosk

- **Host.** `TOURS_HOSTS` is the `tours` surface in `core.middleware.SurfaceMiddleware`; only `TOURS_ALLOWED_VIEW_NAMES` and allauth sign in resolve there, and the views 404 elsewhere (`tours_surface_only`). The rate limits key on `CF-Connecting-IP` (`core.abuse_limits.client_rate_key`), so the `tours` CNAME must stay proxied through Cloudflare.
- **Links** carry `self_serve_token` (random, stored, lives as long as the booking; unknown token is a friendly 404). Reschedule and Cancel refuse through `self_serve_refusal` (cancelled or started only; no cutoff, #1739); Cancel's GET only confirms. While not accepting bookings, Reschedule moves nothing and Cancel still works. Analytics redacts it.
- **Abuse.** Booking POST spends `record_keyed_attempt("tour_booking", ...)` first, then a `website` honeypot. The kiosk has its own scopes (`tour_kiosk_booking`, `tour_kiosk_check_in`, `WALK_IN_SCOPE`), never the website's.
- **Kiosk** (`tours/kiosk_views.py`, `tours/kiosk.py`, `templates/tours/kiosk/`): an admin creates or rotates the key on Settings (`tours:kiosk_key`); the link sets cookie `pl_tour_kiosk` holding the key's SHA-256, never the key. Without a valid cookie every kiosk path redirects to the public booking page. Rotating the key means updating `/etc/kiosk.conf` on cairn and restarting the `kiosk` service. Check in (`kiosk.name_matches`) never marks attended; a tapped name asks "Is this you?" first. Nothing lingers: `never_cache`, `autocomplete="off"`, results popped from the session, idle reset in `static/js/tours-kiosk.js`. cairn has a keyboard and no pointer: keep every screen keyboard drivable (`[data-kiosk-arrows]`, Escape goes home). Guides appear by first name only.

Public URLs (`tours/public_urls.py`): `tours_public:book` (the host's root), `manage`, `reschedule`, `cancel` under `/tour/b/<token>/`. Kiosk (`tours/kiosk_urls.py`, `/kiosk/`): `tours_kiosk:home`, `check_in`, `check_in_result`, `book`, `booked`, `walk_in`.

## Emails and notices (`tours/notify.py`, `templates/tours/emails/`)

- Visitor emails (`tour.visitor_update`, by `email_to`, off the settings matrix) carry `build_ics` (UID `ics_uid`, SEQUENCE `sequence`, UTC). Guide notices go to `Recipients.TOUR_GUIDES` (the tour's guide, or admins when it has none).
- **A link in an email never acts** (mail scanners open links): Confirm, Decline and trade links open the Upcoming row.
- Every tours `.txt` body is wrapped in `{% autoescape off %}`; HTML stays escaped.
- Reminder: `notify.tour_reminder_occurrences` from the `send_daily_reminders` run, booked tours only.
- **Tour Follow Up** (prices fixed in the template): one message to guest and the also-to address, so `core.email.send`, not `emit`. Claim first (`claim_follow_up`), release on failure. `send_follow_up` (Past tab, `again=1` for Send Again) and `send_due_follow_ups` (job `send_tour_follow_ups`, only tours ended after `follow_up_auto_since`). The job tries each tour once: a failure stamps `follow_up_failed_at` and never retries.
- **Sorry we missed you** (`emails/visitor_missed_you.*`): `mark_tour_outcome` queues `tours.tasks.send_missed_you_email` on a new No show; `notify.send_missed_you` claims first (`claim_missed_you`), never before `MISSED_YOU_SINCE`, never twice. A failure raises `MissedYouNotSentError` and is not retried.

## Google Calendar per guide (`tours/google.py`, `tours/calendar_sync.py`)

- Off until `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` are set (`google.is_configured`); set them on the web service and the scheduled tasks cron. Tokens are encrypted under `STRIPE_FIELD_ENCRYPTION_KEY`.
- OAuth: `state` in the session under `GOOGLE_STATE_SESSION_KEY`, popped once; scopes `calendar.events.owned` and `calendar.calendarlist.readonly`, both required. Connect and the callback land on My Hours (`MY_HOURS`); only the viewer's own calendar connects. The card is `hours/partials/_google_calendar.html`.
- **Nothing in a visitor's request calls Google**; pages read the cached busy spans. Google is called only by the `sync_tour_calendars` job, Connect and Disconnect.
- **Writes:** the signal receiver `queue_booking_sync` only marks the sync row due (`mark_due`, raising `generation`); `sync_due_bookings` claims and writes. Due clears only if the generation still matches. Event ids are ours (`event_id_for`), so a lost create or reconnect updates in place. Events carry no attendees and never the visitor's self serve link.
- **Limits:** one `RunGuard` per run; `run_budget` is shorter under Run now, which runs inside a web request.
- **Broken:** `mark_broken` (one conditional UPDATE, one notice) after a refused refresh or a 401 on a fresh token; broken busy times are ignored.
- A Google clash never takes a booked tour away; `alert_busy_conflicts` bells the guide.
- **Orphan events:** `TourCalendarCleanup`, `run_cleanups`, queued by `forget_deleted_booking` (`pre_delete`); a write claims a queued delete first (`_hold_queued_delete`).
- The job fails (Webmasters hear daily) when a write failed 4 times in a row or a connected calendar is unread for over an hour.

## Get Set Up and the Guide tab

`views._setup` puts the Get Set Up card (`tours/setup.py`, `TOUR_GUIDE_SETUP`) above every tab for a grant holder; the calendar and hours steps need Full. The $50 `PAY_RULE` is recorded as a `billing.TourCredit` when the visitor joins (#1311, `billing/tour_credits.py`, which matches a tour by email, account, full name (`kiosk.full_name_matches`) or phone). The Guide tab (`tour_guide`) renders the wiki page linked by `WikiPage.guide_for`.

## Staff pages

Upcoming, Past and Cancelled (`tours/bookings.html`, `partials/_booking_row.html`): a tour is on Upcoming until it ends, then Past, and one cancelled, declined or lapsed is on Cancelled (`TourBookingQuerySet.upcoming`, `past`, `cancelled`, #1885). From its start a tour is marked, no longer moved, traded or cancelled (`can_mark`, `can_change`; a walk in under way keeps both). Every cancel goes through `TourBooking.cancel(reason, ...)`. Every guide's bookings, `?show=` (`SHOW_CHIPS`), `?guide=`, `?notes=<pk>` opens Notes. Reschedule and cancel answer `HX-Redirect` to the tab they came from (only under `/facility-tours/`). Settings (`tours/settings.html`) saves itself through hub's autosave (JSON 200 or 422 by field). My Hours lives in the `hours` app; `tours:hours` and the old save URLs (`tour_old_hours_editor`) only redirect there, writing nothing.

Leaderboard (`tour_leaderboard`, `tours/leaderboard.py`, `tours/leaderboard.html`, #1711): read only, Tour Guides and admins; anyone else gets a 403, not the Give Tours landing. Per member: tours given (attended bookings, one per guide and start, so extra parties count once), Joined and Referrals (`billing.TourCredit` by kind) and Earned, in three queries. Tours count by `starts_at`, credits by `new_member.became_member_at`, over local days (`hub.growth.DateRange`); This Month is the default. Every Tour Guide has a row; anyone else only with a tour or credit in the dates. The date bar is Growth's markup and `growth.css`; From and To show only once Custom is picked. Each row also counts tours to mark: the Past tab's rows still Booked (`TourBooking.objects.past`), whatever the dates, linking to Past with `?guide=`.

Someone from this tour joined (`tour_booking_joined`, `partials/_joined_confirm_body.html`, #1711): on an attended Past row, admins only (403 otherwise), pick a member from `billing.tour_credits.recent_joiners` and `credit_tour_by_admin` records the guide's $50 tour credit (origin and matched_by `admin`) and sends the #1311 notice; `TourCreditRefusedError` comes back as the toast. The same write is `POST /api/v1/tour-credits/` (`tours/api_views.py`, `IsFogAdmin`), a refusal a 400.

URL names live in `tours/urls.py` (namespace `tours`): tabs `upcoming`, `past`, `cancelled`, `leaderboard`, `add`, `calendar`, `calendar_events`; per booking `booking_*` under `bookings/<pk>/` (notes, reschedule, cancel, mark, joined, follow up, confirm, decline, trade, take, give, trade answer and withdraw); `notice_save` and `confirm_mode_save` (My Hours' Booking Notice and Confirming Bookings cards, `partials/_notice.html`, `partials/_confirm_mode.html`); `google_connect`, `google_callback`, `google_calendar`, `google_disconnect`; `guide`, `give`, `become_guide`; admins' `settings`, `kiosk_key`, `priority_hours_save`.

Jobs: `send_tour_follow_ups`, `sync_tour_calendars` (`core/scheduled_jobs.py`, `tours/management/commands/`). Tasks: `tours/tasks.py`.

## Specs

`tests/tours/` (no `tours/spec/`); browser flows in `tests/e2e/tours_kiosk_spec.py`, `tests/e2e/tours_upcoming_spec.py`, `tests/e2e/tour_trade_spec.py`, `tests/e2e/tour_hours_spec.py`. Google HTTP is `httpx`, mocked with `respx`.
