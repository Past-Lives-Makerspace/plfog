# plfog Codebase Index

## Apps

| App | Purpose |
|-----|---------|
| `membership/` | Core domain: Member, Guild (+ staff roles, orientations, FAQ/links/announcements), Space, Lease, voting, funding snapshots |
| `classes/` | **Book CMS** — classes: offerings, sessions, registrations, approvals, discount codes, instructor emails, CSV export (public pages on classes.pastlives.space); Eventbrite detail in `classes/AGENTS.md` |
| `billing/` | Stripe tab system: Tab, TabEntry, TabCharge, StripeAccount, Product |
| `core/` | Auth + platform infra: Invite, SiteConfiguration, PushSubscription, notifications/triggers, transactional email (`core.email.send`), SiteActivity, scheduled tasks |
| `hub/` | Member-facing views (guild voting, directory, tab, profile, guild pages) |
| `airtable_sync/` | Airtable bidirectional sync for members, plans, spaces, leases, votes |
| `kiln/` | Ceramics Guild kiln tickets (#691), a tab on that guild's page: tickets with photos and flags, loading, unloading with ready for pickup notices, the kiln log, the clay and glaze lists; see `kiln/AGENTS.md` |
| `polls/` | Polls (#708, back in #925): one site-wide poll on Home while open, one per guild on its page's Polls tab, Past Polls at `/polls/`, Admin Tools > Polls at `/polls/manage/`; never in the Spotlight. See `polls/AGENTS.md` |
| `hq/` | The Holiday Bizarre HQ (Track C): one hub page per event with a hero band, goal chips and four door cards (RSVP, Volunteer Sign-up, Vendor Tables, the PL Ledger), for admins and guild officers only (#1307); `manage.py seed_holiday_bizarre --event <pk>` writes Lee's hub, doors, goals and shifts from `hq/holiday_bizarre.py`; see `hq/AGENTS.md` |
| `tours/` | Facility tours (#947; not the in-app guided tours in `core/tours.py`): Tour Settings, each Tour Guide's weekly tour hours and days off, bookings, and open tour times computed live (`tours/availability.py`); the visitor booking site on tours.pastlives.space with its emails and reminder (#948, `tours/booking.py`, `tours/notify.py`); the staff's Upcoming and Past tabs with reschedule, cancel and attendance (#949); the front desk kiosk on cairn, check in or schedule a tour (#950, `tours/kiosk.py`, `tours/kiosk_views.py`); each guide's Google Calendar, tours written to it and busy times hiding tour times (#951, `tours/google.py`, `tours/calendar_sync.py`, the `sync_tour_calendars` job); see `tours/AGENTS.md` |
| `hours/` | One set of hours per person for every kind they give (#1300): `Hours` (the time, once) ticked by `tours.TourHours` and personal `OrientationAvailability` rows through their `hours` key, and `DayOff` for every kind. Part 1 builds them underneath, kept in step by the old editors' saves; part 2's `hours/busy.py` is the one rule for what holds a person's time; part 3 is the read only My Hours page at `/hours/` (`hours/page.py`, `hours/views.py`). See `hours/AGENTS.md` |
| `social/` | The Social Media tab (#1457), PLM's content library for Instagram, built in parts. Part 1: `Submission` and its `Asset` files (bronze: what members sent in), Instagram's own limits in one module (`social/instagram_limits.py`), and direct browser uploads to a private R2 bucket, `SOCIAL_R2_BUCKET_NAME` (`social/uploads.py`; dark while it is blank). Part 2a: the sidebar's Social Media entry and the members' Submit Content page (`/social-media/`); see `social/AGENTS.md` |
| `sell/` | Sell Your Work (#1484), built in parts: members list a `Piece` (photos fixed once listed, a price of at least $1, quantity, co-artists) behind the `BillingSettings.piece_sales_enabled` switch, off by default. Part 1 is the members' list, New Piece, Edit, Hide and Relist at `/sell/`; part 2 Print Label with the QR at `/sell/<pk>/label/`; part 3 the public piece page at `/p/<uuid>/`; no money yet. See `sell/AGENTS.md` |
| `plfog/` | Django project: settings, urls, wsgi, auto_admin, adapters |

Those thirteen plus `plfog/` are the whole of `INSTALLED_APPS` for this project. Other top-level directories are not Django apps:

| Directory | What it is |
|-----------|-----------|
| `api/` | DRF permission classes (`IsFogAdmin`, `IsFogAdminOrReadOnly`) used by `membership/api_views.py` and `core/api_views.py` (the public classes read, `classes/api_views.py`, takes no auth, #1756; the admins' class authoring, `classes/authoring_api_views.py`, takes `IsFogAdmin`, #1793), and `schema.py`'s `operation()`, which gives every endpoint its summary and auth line in the OpenAPI schema at `/api/v1/schema/` and `/api/v1/docs/` (#1791; guide in `docs/api/README.md`). Not an installed app. |
| `mobile/` | The Capacitor shell that wraps the live site for the App Store and Google Play. Nothing in it renders UI; see `mobile/README.md`. |
| `assets/` | One showcase hero image that `demo_data` seeds. Not served as static. |
| `scripts/` | Developer and CI helpers: the pre-push hook source, screenshot capture, the email gallery build, demo seeding. |
| `changelog/`, `changelog.d/` | The folded version and its unreleased fragments; see `changelog.d/README.md`. |

## Key Models

### membership
- `Member` — makerspace member; has Status, MemberType, FogRole; linked 1:1 to User via allauth
- `MembershipPlan` — tiered pricing (monthly_price, deposit_required), read from Airtable's PLANS table; a placeholder row (`is_placeholder`) means no plan. `membership/memberships.py` starts, edits and ends memberships (#1894). `OrientationStart` is an upcoming member waiting for an orientation to be marked oriented (#1895)
- `Guild` — interest guild; members vote on which guild receives funding
- `GuildStaffMembership` — guild staff roles (co-lead/secretary/treasurer/orienter); each grants full lead authority
- `AdminCapability` — scoped admin authority per member (class/space/discount/calendar/billing approver, Tour Guide); routes the matching approval/alert notifications AND grants the action, decoupled from the `fog_role=admin` tier
- `GuildMembership` — a member's membership in a guild
- `GuildOrientationSettings` / `GuildFAQItem` / `GuildLink` / `GuildAnnouncement` / `GuildImage` — guild-page content & orientations
- `OrientationType` — one kind of orientation a guild offers (Shop Basics, Lathe, …) with its own duration/price/seats/location; `OrientationAvailability`/`OrientationSlot`/`OrientationBooking` each FK a type; "oriented for the guild" = any completed type, one live booking per (type, member)
- `VotePreference` — persistent 3-choice ranked vote per member (synced to Airtable)
- `FundingSnapshot` — immutable historical funding calc; guild allocations stored in results JSON
- `Space` — physical space (studio/storage/parking/desk); linked to Airtable
- `Location` — a named area of the building, optionally a guild's (#616); classes, events, orientation types and equipment point at it through a nullable `area` FK, and `membership/services/location_status.py` lights it on the guild page; `location_activity.py` beside it is the one reader of what uses a Location, and `room_clashes.py` the one rule on whether it is taken (#1952)
- `Lease` — tenant→space via GenericForeignKey (tenant = Member or Guild)
- `ShelfUnit` / `Cubby` — a guild's own rentable cubbies on shelf units drawn as grids (#977); rules and read models in `membership/cubbies.py`, the staff manager in `hub/cubby_views.py` and `hub/cubby_forms.py`. `CubbyWaitlistEntry` (#980) is a member waiting for any cubby in a full guild, `membership/cubby_waitlist.py`. Not the Past Lives house cubbies, which are Airtable `Space` rows
- `MemberEmail` — additional email aliases per member

### billing
- `BillingSettings` — singleton (pk=1); controls charge frequency/day/time, default_tab_limit
- `StripeAccount` — a guild's own Stripe account, where its cubby rentals are charged (#1533)
- `Product` — purchasable product offered by a guild
- `Tab` — one per member; accumulates entries; holds stripe_customer_id + payment_method
- `TabEntry` — single line item; pending until included in a TabCharge
- `TabCharge` — batched Stripe charge; status: pending→processing→succeeded|failed
- `Fine`, `FineSplit`, `FineRecompense` — a member's fine under the Fines Policy, its split lines, and work agreed on instead of paying (#1676); rules in `billing/fines.py`, pages in `hub/fine_views.py`

### core
- `SiteConfiguration` — singleton (pk=1); controls RegistrationMode (open / invite_only)
- `Invite` — email invite with pre-created Member placeholder; accepted on signup
- `PushSubscription` — Web Push subscription per user
- `core/tasks.py` — the durable task queue (#1150, ADR 0003): `enqueue_on_commit` for `@task` work after a save, run by the `db_worker` process; a failed task alerts the Webmasters (`automation.failed`); `check_task_queue` watches it every 15 minutes, `prune_task_results` prunes it daily
- `core/discord_gateway.py` — Fog Bot's live Discord reaction listener (#1270), run beside the queue by `run_worker`: a reaction on a role message enqueues `membership.discord_sync.apply_reaction`; `supervise` restarts a client that raised (5 s doubling to 5 min, an error after 10 minutes down)
- `core/threads.py` — the shared conversation thread: abstract `ThreadMessage` / `ThreadPhoto` bases each domain builds its own tables on (`FeedbackComment`, `OrientationBookingMessage`), with one rule for who hears a message
- `Notification` / `NotificationPreference` — per-user in-app notifications + per-trigger channel prefs (the `core/triggers.py` catalogue, sent by `core.events.emit.emit`)
- `TransactionalEmailLog` — logs every email sent via `core.email.send()` (sync; console in dev, Resend in prod)
- `SiteActivity` — cross-app activity/audit feed; `SITE_ACTIVITY_CATEGORIES` groups its kinds for the feed's Category filter (`core/activity_feed_filters.py`). A row's target may word it (`describe_activity` returning an `ActivityLine`: `OrientationBooking` and `SpaceRequest` name the member and what for, and the note); `payload["note"]` shows on any row, `payload["automatic"]` marks a job's doing ("System"), and a person's row logged with no actor reads "Not recorded". `SiteActivity.stray_rows()` (the request rows the cancel bell once wrote with no booking) stay out of the feed and the Usage counts
- `core/new_members.py` — Site Activity's New Members tab (#1115): each member the Airtable pull added lately with their welcome email (read by `awaiting_welcome_email`'s own conditions) and first sign in, and a lookup that searches the portal (`MemberQuerySet.matching_name_or_email`) and Airtable live

### polls
- `Poll` / `PollChoice` / `PollVote` — a question, its 2 to 6 answers and one anonymous vote per member; `Poll.guild` (blank is site wide); none posted since #1764 (every New Poll is an email poll) in that scope, `PollCard` is one poll as one member sees it, `GuildPolls` a guild's Polls tab; written answers (`allows_write_in`, `PollVote.write_in`, named or Anonymous) where the poll takes them
### hq
- `EventHub` / `HubCard` / `HubGoal` — the Holiday Bizarre HQ: the one open hub, its door cards (kind, words, hidden) and its goal chips; `hq.services.goal_rows` counts the live kinds; `hq.access.can_run_hq` is who may open it (admins and ACTIVE guild officers)
### classes (book CMS; public pages on the classes host)
- `Category` (+ `verbose_name`) — class grouping; **UI labeled "Guild"** (see relabel plan); optional FK to `membership.Guild`
- `ClassOffering` (+ `ClassOfferingQuerySet`) — a class; status DRAFT/PENDING/PUBLISHED/ARCHIVED; `public()` / `bookable()`; one review gate per class (#1183); instructor welcome-email fields
- `ClassSession` — individual dated session (`starts_at` / `ends_at`); a series offering has many
- `ClassApproval` (+ QuerySet) — review gate rows (guild lead, or admin with no guild lead) with tokenized review links
- `ClassMessage` / `ClassMessagePhoto` — a class's messages between its instructors and its reviewers (the shared thread, `core/threads.py`, #975). `ClassOffering.post_message` always tells the other side minus the author (`class.message_to_reviewers` to the first gate's audience plus reviewer side writers who still review, never all admins; `class.message_to_instructors` to every instructor); `write_message` tells nobody: a decision's note (`ClassApproval.decide`, the note stays on the row too) rides on its own notice. `message_side(user)` decides who reads and writes (instructors; the guild's lead and Class Reviewers, CMS Administrators, admins). The thread hangs off the class, so a resubmit that deletes a bounced row keeps it; `0096` carried every earlier note in
- `Registration` — a signup; status PENDING/CONFIRMED/WAITLISTED/CANCELLED/REFUNDED; `self_serve_token`
- `RegistrationQuestion` / `RegistrationAnswer` — custom per-class signup questions
- `DiscountCode` (+ QuerySet) — discount codes that work everywhere, on one class or on every class one instructor teaches (`honoured_on`)
- `ClassImage` (gallery) · `Waiver` · `InstructorMessage` / `InstructorMessageRecipient` (instructor→registrant messaging)
- `CmsActivity` — classes activity feed (mirrors to `core.SiteActivity`)
- `ClassSettings` — singleton (pk=1); reminder timing, email footers, admin-notify emails

## URL Structure

Routes live in each app's `urls.py`, mounted in `plfog/urls.py`. `core/middleware.py` decides which host serves which path.

## Test Structure

BDD/spec style (pytest-describe, `*_spec.py`, `describe_*` / `it_*`). Specs live under `tests/<app>/`, mirroring app names; `billing/spec/`, `classes/spec/` and `core/spec/` hold older ones. `tests/e2e/` is the Playwright suite.

Factories: `classes/factories.py`, `tests/membership/factories.py`, `tests/billing/factories.py`.

> `context_*` blocks are **not** collected — use `describe_*` for every nested block (see STANDARDS.md §7).

Root `conftest.py` provides:
- `_disable_airtable_sync` (autouse) — sets `AIRTABLE_SYNC_ENABLED=False`
- `_fake_stripe_keys` (autouse) — uses test-safe fake Stripe keys

## External Integrations

| Integration | App | Config |
|-------------|-----|--------|
| Stripe | `billing/` | Keys stored encrypted on `BillingSettings` (and a guild's `StripeAccount`), entered in the app |
| Airtable | `airtable_sync/` | `AIRTABLE_API_TOKEN`, `AIRTABLE_BASE_ID`, `AIRTABLE_SYNC_ENABLED` |
| allauth (email auth) | `plfog/` | `ACCOUNT_*` settings in `plfog/settings.py` |
| Web Push | `core/` | `VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY`, `VAPID_ADMIN_EMAIL` |
| Discord (bot, slash commands, event mirroring, notification webhooks) | `core/events/discord.py`, `core/integrations/discord_events.py`, `hub/discord_commands.py` | `DISCORD_BOT_TOKEN`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_INTERACTIONS_PUBLIC_KEY`, `DISCORD_NOTIFY_WEBHOOK_URL` |
| Release announcements to Discord | `.github/workflows/release.yml` | `DISCORD_WEBHOOK_URL` repo secret |

## Important Patterns

- **Airtable-managed records**: `Member`, `Space`, `Lease` are read-only from Django's perspective — pulled via `airtable_pull` command. No save/delete sync overrides on those models.
- **VotePreference + FundingSnapshot** sync TO Airtable on save (outbound only).
- **Tab.add_entry()** uses `select_for_update()` + `transaction.atomic()` to prevent race conditions on balance checks.
- **One platform Stripe account** takes every charge except a guild's own cubby rentals; instructor and orientor shares go out as transfers (`billing/payouts.py`). See `billing/AGENTS.md`.
- **Fog roles** map to Django permissions: admin→is_superuser+is_staff, member→neither. There is no Guild Officer role (ADR 0004): guild authority comes from leading or staffing a guild.
- **Class approval** is one gate per class in `ClassOffering` / `ClassApproval` (#1183): submit creates the guild lead gate when the category's guild has a lead, else the admin gate; any approval publishes and closes any other open gate (an admin may approve a guilded class early); a bounce returns the class to draft.
- **All transactional email** goes through the single choke-point `core.email.send()` (logs to `TransactionalEmailLog`). Senders live in `classes/emails.py`. Notifications go through `core.events.emit.emit` with the trigger catalogue in `core/triggers.py` (in-app always; email/push on per-user opt-in).
- **Scheduled jobs** are `ScheduledJob` entries in `core/scheduled_jobs.py`, run by `run_scheduled_tasks` (Render cron every 15 min); class and tour reminders go out through `send_daily_reminders`.

## Version & Changelog

`VERSION` and `CHANGELOG` are **computed at import** in `plfog/version.py`, folded by `plfog/changelog.py` from `changelog/base.json` + `changelog.d/*.toml` + `changelog/history.json`. Nothing hand-edits a version number.

Every PR adds one fragment to `changelog.d/` declaring `bump = "patch" | "minor" | "major"` (`changelog.d/README.md` is the contract); CI fails a PR without one. `release.yml` folds the version, pushes the tag, and announces the fragments that push **added**.

A member-facing fragment also names its `audience` list, its `feature` and its `guidance` level (#1007). `core/guidance.py` is the registry of feature keys (title, where it lives, steps, tour, help key), beside `core/help_registry.py` (Info View keys) and `core/tours.py` (Guided Tours); `docs/GUIDANCE.md` is the contract for the levels and the PR's `**Guidance:**` line. `core/whats_new.py` reads the composed changelog for one viewer (#1007, part 2): the audience keys `request.view_as` puts them in (one query), every entry by tab and by feature 20 a page, the last 30 days as what can be unseen, the seen state on `Member.whats_new_seen` (the badges) and the opened state on `Member.whats_new_opened` (the buttons: one open quiets them until the next release); `hub/whats_new_views.py` serves it as the What's New modal (`hub/AGENTS.md`). `core/templatetags/guidance.py` (part 3) is `{% new_badge "<key>" %}` and `{% whats_new_button "<key>" %}`, on the guild page's tabs and statbar, the tool cards and the tools page title, Home's quick links and the sidebar, and the button in the header of every page a feature key lives on (#1030; `components/page_header.html` takes `new_key=`, the classes shells a `portal_whats_new` block, and `tests/hub/whats_new_on_feature_pages_spec.py` walks the registry); `{% tab_picker %}` carries the badge into the phone picker and `static/js/guidance.js` marks a key seen on the click (`FRONTEND.md`, New! badge and What's New button).

## Deployment

- **Production**: Render.com (`DATABASE_URL` points to PostgreSQL)
- **Local**: SQLite (default when `DATABASE_URL` unset); the dev stack is `docker compose up -d` (`README.md`)
