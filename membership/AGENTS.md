# membership app

Core domain: members, guilds, permissions, spaces, cubbies, orientations, equipment reservations, Discord and funding votes.

Specs live in `tests/membership/`; factories in `tests/membership/factories.py`.

## Models

| Model | Notes |
|---|---|
| `MembershipPlan` | A plan in Airtable's PLANS table, or a placeholder (`is_placeholder`) that stands for no plan, since `Member.membership_plan` is never null. Read `Member.plan` and `Member.price_label`, never the FK's price. |
| `Member` | Primary actor, 1:1 to User. Read email via `member.primary_email`. `whats_new_seen` is written only by `core.whats_new.mark_seen`, `whats_new_opened` only by `core.whats_new.record`. |
| `MemberEmail` | Pre-signup email aliases; promoted to allauth `EmailAddress` on signup. |
| `Guild` | Interest guild; `guild_lead` FK; receives funding votes. |
| `GuildStaffMembership` | Staff role on a guild (co_lead, secretary, treasurer, orienter), optional title, `can_review_classes`. |
| `GuildMembership` / `GuildInvite` | Roster row (`source`, `reacted`) and an open invite (`uq_guildinvite_open`, one per member per guild). |
| `VotePreference` / `FundingSnapshot` | A member's three guild votes; an immutable result made by `FundingSnapshot.take()`. Both push to Airtable on save. |
| `Space` / `Lease` | Physical space; lease with a generic tenant (Member or Guild), active when started and not ended. |
| `Location` | A named area of the building; `area` FK on classes, events, orientation types and equipment. |
| `EventRSVP` | One RSVP to a `CommunityEvent`: a member row or a guest row (`ck_eventrsvp_member_or_email`). Guest names never reach other members. |
| `OrientationBookingMessage` / `EquipmentReservationMessage` | Thread messages (`core/threads.py`) on a booking or reservation. |
| `ShelfUnit` / `Cubby` | Shelves and one cubby. Archived, never deleted. |
| `CubbyRental` / `CubbyPayment` / `CubbyWaitlistEntry` | Subscription, paid invoice, waiting member. |
| `DiscordRemoval` / `DiscordReconnectNudge` | Discord removal; reconnect nudge. |
| `OrientationDayOff` | Legacy; every save and delete recopies the person's `hours.DayOff` rows, which are what is read. Days off are set on My Hours. |

## Email Model

| Store | Role |
|---|---|
| `Member._pre_signup_email` (DB column `email`) | Source of truth ONLY when `Member.user` is None (imported members not yet signed up). |
| `allauth.account.EmailAddress` | Source of truth for any Member with a linked User. Owns login, verification and the primary flag. |
| `User.email` | Mirror kept in sync by allauth. Never read or write it directly from app code. |

- **Reading:** use `member.primary_email`: the primary `EmailAddress.email` for linked members, `_pre_signup_email` otherwise, falling back to `user.email`.
- **Exception:** `airtable_sync/` reads `_pre_signup_email` directly, because Airtable is the source of truth for unlinked members and sync must not re-enter allauth.
- **Writing:** members manage their own emails at `/accounts/email/` (`account_email`), served by `plfog.urls.HubEmailView`, a subclass of allauth's `EmailView`: POSTs (add, make primary, resend, remove) run allauth's logic, and GET and every success redirect to `/settings/?tab=account`, the Manage Email Addresses card.
- **Admin:** `MemberEmailInline` shows **only** for unlinked members; once linked, allauth `EmailAddress` is the truth.
- **Login:** login-by-code matches any verified `EmailAddress`, so any verified alias works. `MemberEmail.objects.migrate_to_user(user)`, called from the `ensure_user_has_member` signal, promotes pre-signup aliases on signup.

## Airtable Sync

`Member`, `Space` and `Lease` are read from Airtable by `airtable_pull`; treat their fields as read-only. Two exceptions. Manage Memberships (below) sends the membership fields it changes. A portal status change made anywhere else (not the pull's, marked by `_skip_airtable_sync`) enqueues `airtable_sync.service.push_member_status` on commit, which writes Status only.

## Memberships (#1894)

- `membership/memberships.py` is the only writer of `membership_starts_on`, `membership_ends_on` and `OrientationStart`: `add`, `start`, `edit`, `cancel`, `undo_cancel`, `remove_start`, and `run_due` (the hourly `run_membership_dates` job). Each locks the row, saves through `Member.save` and writes one `SiteActivity` row. `start` is the one way someone becomes a member there; call it for any new way in.
- The last day is the last day with access. Never infer it from `cancellation_date`, which Airtable fills and old Active records still carry; the pull only moves or clears a last day already set here and already sent.
- `membership_undo` holds what a later start or a coming last day replaced. `edit(opened=)` applies only what the window changed and refuses a clash.
- Someone waiting for a later start is a Guest (or still Former), never Invited, which a first sign in turns Active.
- **After an orientation (#1895).** An `OrientationStart` row is an upcoming member waiting on one tied booking; `Member.is_upcoming` covers both kinds of waiting. Only `orientations.mark_oriented`, a person's press, starts them, in the transaction that marks the booking. `auto_complete` skips a tied booking for good, so a past Confirmed booking may be one nobody has settled. A tie is live only while its booking `is_awaiting_orientation`, so an ending needs no hook. Only Manage Memberships and Add a Member's list tie (`request_orientation(for_membership=True)`); Someone New, records and bills never do. Locks: booking, then person; a road that books takes the booking locks before the person's row. Lock a row with no join and read its related rows after: PostgreSQL finds no row when one it joined was swapped while the lock waited.
- An own price of $0 is comped. `airtable_type` is for show; `member_type` alone counts in guild voting.

## Roles and edit authority

- `fog_role` is `admin` or `member`; only an admin may change it. Never set `is_staff`/`is_superuser` directly: `Member.set_fog_role()` calls `sync_user_permissions()` (admin: both True; member: both False).
- **There is no Guild Officer role** (`docs/adr/0004-guild-officer-is-leadership-not-a-role.md`). Own guild = leadership, every guild = admin. Never reintroduce a hand-set cross-guild tier; `membership.permissions.is_effective_staff` means an effective admin.
- A guild's lead is **only** `Guild.guild_lead`; that FK alone grants edit rights. `MemberType.GUILD_LEAD` is an Airtable label and grants nothing. Never gate a guild-lead surface on `is_staff`, `fog_role` or `member_type`.
- **Every staff role grants the lead's authority except class review**, which belongs to the lead and staff marked Class Reviewer (`Guild.set_class_reviewer`, gate `permissions.can_set_class_reviewers`; `Guild.class_reviewers()`, `Guild.reviews_classes`).
- **One source of truth:** `membership/permissions.py`: `can_edit_guild`, `can_manage_cubbies` (`cubby_guilds`), `can_invite_to_guild`, `can_edit_class`, `can_edit_category` (all `view_as`-aware). Role checks outside a request: `Member.can_edit_guild`, `Member.can_edit_class`, `ClassOffering.objects.editable_by(member)`. Never reimplement these inline.
- Helpers: `Member.is_guild_staff`, `Member.staffed_guilds`, `Guild.is_staffed_by`, `staff_by_role`, `leadership_members`, `Member.guild_roles()`.
- **Two doors, one set of methods.** The guild Staff tab and the member edit page's Guild Roles (`templates/hub/admin/_guild_roles.html`) change the same rows through `Guild.add_staff`, `Guild.remove_staff`, `GuildStaffMembership.retitle`, `Guild.assign_lead`, `Guild.clear_lead`; `GuildStaffMembership.title_problem` validates titles. Never write a staff row inline in a view.
- Guild is not in the Django admin. Assign a lead with `manage.py set_guild_lead --guild <name|id> --member <email> --by <your email>`; find drift with `manage.py audit_guild_leads`.
- **Vocabulary:** *lead* = `Guild.guild_lead`; *staff* = a `GuildStaffMembership` holder; *guild leadership* = both, per guild. Never call them a "Guild Administrator": "Administrator" is reserved for Admin Capabilities. Copy for a lead + staff audience says "lead or staff".
- `Guild.cubby_payee` is one of the lead and staff or nobody; `drop_cubby_payee_unless_leader` runs from `remove_staff`, `assign_lead`, `clear_lead`.

## Admin Capabilities

An `AdminCapability` both **routes** notifications to its holder and **grants** the action. `Member.has_admin_capability(cap)` is the gate; `Member.sync_admin_capabilities([...], granted_by=...)` reconciles to a set. Assigned on the hub Member edit page's Permissions tab (`hub.forms.MemberCapabilitiesForm`); a full admin may self-grant from View As (`hub.views.view_as_capability_set`).

| Capability | Routes | Grants |
|---|---|---|
| `CLASS_APPROVER` (CMS Administrator) | `class_review_requested` for lead-less categories | approve classes |
| `SPACE_APPROVER` (Space & Cubby Administrator) | `space.lease_requested`, `space.cubby_requested` | review space requests |
| `DISCOUNT_APPROVER` (Discount Code Administrator) | `discount_code.instructor_made` (digest line) | approve any discount code |
| `EVENTS_APPROVER` (Calendar Administrator) | `event.submitted` | review proposals, Manage Events (`events_admin_access_required`), `can_administer_events` |
| `BILLING_APPROVER` (Billing Administrator) | `billing.charge_failed_admin`, `refund_failed`, `billing.late_fee_orphan_payment`, `membership.orientation_orphan_payment`, `classes.billing_review_alert` | admin Payments (`billing_admin_access_required`), amounts Hidden without `FINANCIALS` |
| `FINANCIALS` (#1892) | the monthly money report | every amount on Payments and Reports, Reconciliation's actions (`financials_required`) |
| `REFUNDS` | nothing | Stripe refunds (`refund_authority_required`) |
| `EQUIPMENT` (Equipment Administrator) | only the fallback for equipment with no managers or guild leadership | create and manage all equipment |
| `SPACE_MANAGER` | nothing | create rooms and spaces; manages only what they add |
| `RESERVE_LOCATIONS` (#1952) | nothing | reserve items set to guild staff and approved members; also given and removed by the guild Site Settings names (`permissions.can_approve_reservers`) |
| `EVENT_CREATOR` | nothing | the event composer; every event is review-first (`permissions.event_create_mode`) |
| `WEBMASTER` | `automation.failed` (once per job per Pacific day) | nothing |
| `COUNCIL_SECRETARY` | nothing | the Council Reminders page (`council_secretary_required`) |

- **Financials has its own grant rule (`membership/financials.py`, #1892).** Only a holder gives it or takes it away; any admin may give the first one only while no grant exists at all, usable or not; the last holder keeps it. `give_financials --member <email> --by <admin email>` gives it from the server, whoever holds it. A holder is Active with an account that can sign in. Both writers call `check_change` under `financials.lock()`, a bulk sync by someone who may not change it keeps the grant, and account deletion passes `deleting_account=True`. The Django admin page for permissions leaves Financials rows read only.
- **Routing (`core/events/resolvers.py`):** a capability resolver returns ONLY holders; an admin without the capability gets nothing. `guild_leadership_or_*` resolvers **compose** (guild present: that guild's leadership only; absent: the holders), never a union.
- **Settings page (`core/events/settings_matrix.py`):** staff events sit in one "Admin / Permissions" section, grouped by permission; a row shows only to someone the send path would deliver to (`_eligible_for`). A forced email only padlocks the Email cell.
- **Permission rows.** Every permission change writes one `SiteActivity` row through `permission_grants.log_change(member, grant, change, *, by, ...)` (kinds `PERMISSION_GRANTED` / `PERMISSION_REMOVED`, posted to the leadership activity channel). The methods that change a permission call it, never a view: `sync_admin_capabilities`, `set_admin_capability`, `grant_instructor(by=)` / `revoke_instructor(by=)`, `apply_admin_role`, `set_fog_role`, `Guild.set_class_reviewer`, `add_staff`, `remove_staff(changed_by=)`, `assign_lead(changed_by=)`, `clear_lead(changed_by=)`. A change to nothing writes nothing; a retitle is not logged; a row with no actor names nobody, never "System". `set_guild_lead`, `set_fog_role` and `create_admin_user` require `--by <admin email>` (`membership/management/by_option.py`), except `create_admin_user` bootstrapping the first admin (`Member.become_first_admin`).
- **Becoming an instructor is self serve.** Host a Class ends in Become an Instructor (`classes:teach_become_instructor`), which runs `Member.become_instructor()`: an active member who cannot teach goes through `grant_instructor` as self serve. Every class still goes through class review.
- **Get Set Up.** A permission with a spec in `membership/permission_setup.py` (`specs()`, from `membership/capability_setup.py`, `membership/grant_setup.py` and `tours/setup.py`) shows its holder a checklist; `SetupState.load` reads it and finishing awards `LeadershipBadge.for_permission`. Revoking runs `PermissionSetup.withdraw`. A page hosts cards with `hub.permission_setup_views.page_setups` and `hub/partials/_permission_setups.html`. Adding a permission is a spec, `page_setups` on its page and a seeded guide page; no new views.

## Discord

- **Roles follow the portal.** `core/events/discord_leadership_roles.py` keeps the shared roles named by `SiteConfiguration` ids in step (`MANAGED_ROLES`; blank turns one off); `desired_role_ids` is the one mapping. `fog_role` gives nothing, on purpose. `reconcile_on_commit(*member_ids)` enqueues `reconcile_leadership_roles`; **a new path that changes who leads, guides or teaches must call it** (directly or through `Member.reconcile_discord_roles`). After changing a role id, run `manage.py sync_leadership_roles` (dry run), then `--apply`.
- **Guild roles from reactions.** `reconcile_reactions` in `membership/discord_sync.py` (15 minute `sync_discord_guild_roles` job) and the gateway's `apply_reaction` keep a guild's emoji and roster in step. A portal join that never reacted is never removed. `Member.unsubscribe_from_guild` is the only portal path that deletes a `GuildMembership`; it queues `remove_guild_reactions` so the reconcile does not re-add them.
- **Leadership directory post.** `core/events/discord_leadership_directory.py` mirrors the Leadership Directory into `discord_leadership_directory_channel_id`. Never a user mention (`allowed_mentions` `{"parse": []}`). `directory_on_commit()` is the one trigger; a save that changes directory content must call it. `manage.py post_leadership_directory` previews; `--apply` syncs.
- **Removing ex-members.** A move to Former with Discord linked queues a `DiscordRemoval` (`queue_for_former`); the weekly `process_discord_removals` job (`membership/discord_removal.py`) DMs, then removes. A move to Suspended enqueues `kick_suspended_member` at once, no DM. That job's switch on Automations stops both (`removals_are_on`, #1943): while it is off the pass refuses, Run now and the command by hand included (`JobSwitchedOffError`, no run recorded), a suspension queues nothing, and a retry still waiting closes its row. Copy that promises a Discord removal asks `removals_are_on` first. One open row per Discord id (`uq_discordremoval_open`); `keep_reason` closes a row whose member is no longer Former. Admins cancel through `cancel_locked`.
- **Coming back.** Discord OAuth asks for `guilds.join`; `link_and_import` runs `put_on_server`, which never raises, and re-adds guild roles after a put back. `Member.needs_discord_rejoin` swaps the CTA to Rejoin.
- **Reconnect nudges.** `manage.py nudge_discord_reconnect` (`membership/discord_reconnect.py`) lists Active linked members missing from the server; `--send` opens one `DiscordReconnectNudge` each, ever. A blank server id, bot token or unreadable list nudges nobody.

## Orientations

- **Who runs them.** `Guild.orientor_ids()` and `Equipment.orientor_ids()` (Active only) are the one predicate; SQL twins `OrientationSlotQuerySet.with_current_orientor()`, `OrientationAvailabilityQuerySet.with_current_orientor()` and `OrientationAvailabilityBlockQuerySet.offered()`. `orientations.retire_stale_orientor_hours` removes the open times that fall outside it (on a save moving a member off Active, and the daily job); a booking's own one-off times are never touched. `assign_lead` and `clear_lead` delete nothing.
- **Leaving keeps the hours.** Whoever stops running orientations (staff removal, the daily job, leaving Active) loses open times through `retire_open_slots` and keeps their `OrientationAvailability` rows, `is_active` unchanged (#1857). `Guild.add_staff` and the tool's Staff tab offer them again at once (`resume_orienter`, `resume_equipment_orienter`); every other way back waits for the nightly generation. Only `retire_rule`, an explicit delete, removes a row. So a row does not mean its person is an Orientor: whatever counts or shows hours as offered filters `with_current_orientor()`.
- **Who may act vs who is told.** Acting is `hub._require_can_manage_booking` / `OrientationBooking.may_be_run_by` (lead, staff, admins). Telling is the `orientation_requested` resolver (`core.events.resolvers.guild_orienters_or_equipment_managers`): a personal slot reaches its Orientor alone; otherwise every `orienter` staff row, then the lead, then the whole leadership. The request email is forced. The lead and Co-Leads hear confirmations (`orientation.confirmed_to_lead`). Credit is decided only by `OrientationBooking._runner_for`.
- **Someone who is not a member (#1893).** Add a Member's Someone New calls `orientations.request_orientation_by_email`: `core.services.guest_account.member_for_email` finds the person by any address on file, or makes a guest, and nobody's status changes. `Member.is_nonmember` (Guest or Former) pays no late fee (`late_cancel.policy_for`) and gets no "new member" Discord welcome. An email to `Member.is_locked_out` links nothing in the portal but the signed `hub_orientation_action` page: a new link in an orientation email goes inside `{% if not locked_out %}`.
- **Messages.** `OrientationBooking.post_message` and `EquipmentReservation.post_message` always tell the other side; `write_message` tells nobody. A checkout hold has no thread (`takes_messages`). Load threads with `with_thread()`.
- **Card holds.** Paid orientation checkouts (`orientations.start_orientation_checkout`) hold the card (`capture_method = "manual"`). Read what landed from the PaymentIntent through `orientations.landed_payment`, never from `payment_status`. A hold leaves `amount_paid_cents` at 0. Every road to CONFIRMED charges first, in the same transaction; decline and cancel go through `_give_money_back`. The `release_orientation_card_holds` job declines a request still unanswered at `unanswered_deadline`. A request holding a card is never marked oriented.
- **Bills for past orientations.** Record Orientation with Send a bill runs `billing.orientation_bills.send_bill`: the member is oriented at once, never waiting on payment, and no request or orientor notice fires. `bill_state` reads unpaid, paid or cancelled; Resend and Cancel refuse a settled bill (`ensure_bill_payable`). `money_at` is the date every finance reader files a booking under. Reminders: daily `send_orientation_bill_reminders` at `OrientationBooking.BILL_REMINDER_DAYS`, one per step.
- **Price (#1856).** `OrientationType.price_at(slot | window | None, member)` is the one pricing rule; it answers with an `OrientationPrice` (`membership/orientation_pricing.py`: label, explainer, `charge_cents(entered)`). Never work out a percentage anywhere else. Terms (regular, sliding scale, percent off) live on the hours row, the window and the slot (`HoldsPriceTerms`), and count only while the type has a fixed price above $0. Generation copies a row's terms and `_follow_terms` keeps its future times in step, booked or not. A row turned to another orientation retires the old one's future times, booked ones kept and detached; turned back, it takes them back (`_take_back_detached`). A booking records `regular_price_cents`, `discount_kind` and `discount_percent` when it is made and nothing changes them later; a null regular price is a booking from before #1856. Confirm steps post `quote`, checked again under the slot lock, so a price edited meanwhile is refused.
- **First orientation discount (#1856).** `OrientationType.first_discount_percent` and `first_discount_scope` (new to the guild, its equipment included; new to Past Lives; equipment with no guild counts only its own). `Member.first_discount_type_ids(types)` is the one answer to who is new, one query for any number of types; list pages pass its answer as `price_at(..., is_new=)`. It applies at regular and custom times, never on top of a discounted time, and a booking records kind `first`. Every booking road takes `orientations._lock_people` (the orientor's and the booking member's person locks, lower pk first) before the equipment, window and slot locks and prices under it, so two bookings never both get it. `reserve` and `start_reservation_checkout` take the member before the Equipment row when dollar credit is used, to keep that order. Staff adds (`by_staff`) and bills never use it: a seat staff give by hand records the regular price and no discount at any time (`is_staff_seat`), and its member moves it among times with the terms of the one it holds, a sliding scale's minimum included. A booking made with it moves among regular times and keeps its amount.
- **Discounts given (#1856).** `OrientationBooking.objects.discounted()` is the one answer to what counts: a recorded discount with money in hand and not refunded in full (whatever the status), or $0 on a sliding scale while confirmed. Each row carries `discount_cents`, `discounted_at` and its owner (equipment under its guild). The report is `hub/orientation_discounts.py`; its CSV is `orientation_exports.discounts_csv`.
- **Moving.** `orientations.move_orientation` and `propose_orientation_time` act on a requested or confirmed, not yet oriented booking (`ensure_movable`); every move, proposal and answer re-reads under `locked_booking_queryset()`. `moved_by_guild_at` switches off late fees. A guild move keeps the booking's amount, discount and price terms; a member changing their own time is held to times at the same price (`OrientationBooking.costs_the_same_at`), on the ask and on the Orientor's confirm.

## Cubbies

- `membership/cubbies.py` saves, resizes and restores under a lock on the guild row; `Cubby.placement_problems` is the one placement rule. A rented or held cubby cannot be archived or put out of service.
- `membership/cubby_rentals.py` is the only writer of a rental's status. `settle_subscription` is the one mirror: every webhook, the return page and the sweep re-read the subscription from Stripe, so order never matters; Ended is final. Holds are deleted, never ended (`release_cubby_payment_holds`). Raising the floor never changes an existing amount.
- **Stripe account.** `CubbyRental.stripe_account` (null is Past Lives') is fixed at creation and passed as `account=` to every Stripe call; `Guild.cubby_charge_account` is read by `start_rental` only. On a guild account a card is never made the customer's default. Finance readers use `CubbyPayment.objects.on_past_lives_account()`.
- `link_subscription` mirrors a subscription already live on the guild's account (`link_problem`); `stripe_subscription_id` is unique.
- Staff assign Comped or Paid Another Way rentals (`assign_rental`, `assign_problem`) and end rentals with no refund (`end_rental`).
- **Waitlist.** `membership/cubby_waitlist.py` is its only writer. Every change that opens a cubby calls `open_for_waitlist(cubby)` inside it (robust `on_commit`); `notify_next` claims under the guild lock with a conditional update, never `select_for_update().first()`. Pinned by `tests/membership/cubby_waitlist_race_spec.py`.

## Equipment reservations

- **Who Can Reserve (#1952).** `Equipment.who_can_reserve` is read by one rule, `Equipment.reservable_ids`, which `Member.reservable_equipment_ids` answers by role (`booking_blockers`, so every booking road) and `permissions.reservable_equipment_ids` by request (`view_as`). Whoever manages an item may always reserve it. It never touches a booking or hold already made.
- **Rooms (#1952).** A room is an item with `reserves_location` on: a Room or Space under its Location's own guild, one per Location (`Equipment.whole_location_problem`, `uq_equipment_whole_location`).
- **Is the Location free? (#1952)** One answer, `services/room_clashes.py` (`check_room`), for reservations, events and classes; what closes the space refuses, what leaves it open, is one tool, or is a proposal from anyone but an active member trusted with that room (never on a room open to every member) warns. It looks `ROOM_HORIZON` (two years) ahead and no further. Anything a person does that puts an event or a class at a new time or Location saves through `CommunityEvent.save_in_room`, `Equipment.lock_room` with `ensure_reservable`, or `classes/rooms.py`, which lock the Location and its floor first, before any other row, and check only the newly taken times. Jobs and calendar syncs use plain `save`, which never checks.
- **Make It an Event (#1952).** `CommunityEvent.take_over` links a new event to the booking it replaces (`replaces`, one to one); `save_in_room` then ignores that one booking in the clash check and releases it in the same transaction (`EquipmentReservation.release_to_event`, which tells nobody). A proposal that would only warn leaves the booking in place until it is approved; `decline` drops the link.
- `EquipmentReservation.objects.holding()` (counts pending approval and payment) for availability; `confirmed()` for "in use right now".
- `Equipment.charge_cents_for` is the one price engine, `checkout_amount_cents` the one amount check; `reserve()` re-runs it under its lock. `membership/equipment.py`: `start_reservation_checkout` holds `PENDING_PAYMENT`; `finalize_paid_reservation` is the one money-in-hand transition; an unpaid hold is deleted, never cancelled. `refund_if_paid` refunds in full on decline and cancel, except a started paid season (`keeps_payment_on_cancel`).
- **Credit.** Hours credit lives in `billing.Credit` (`Credit.objects.balance_for`) and is never money. A paid booking takes hours, then dollar credit (`equipment.quote_booking`), then the card; `_locked_quote` refuses with `CREDIT_CHANGED_MESSAGE` when balances moved. A reservation is never refunded all as credit.
- **End Early / Sessions.** `EquipmentReservation.end_early`, `start_session`, `stop_session` share one credit path; only the booking's own member may start or stop a session.

## Events

- `CommunityEvent.objects.published()` / `scheduled()` / `awaiting_review()` / `past()` / `declined()`: every live surface keys on one, so a `DRAFT` is invisible by construction.
- `CommunityEvent.publish()` never sends the announcement in the request: `owe_announcement` defers `finish_announcement`; the `finish_event_announcements` job finishes stragglers; the `event:{pk}:published` delivery ledger makes it exactly once.
- `publish(announce=False)` sets `announcement_held`; only `announce_now` releases it. The composer offers this to `can_administer_events` only (API: `api.permissions.MayPublishWithoutAnnouncing`).

## Other modules

- **Council reminders** (#1737): `CouncilReminder` rows (channel, days before, time) are the schedule; `membership/council_reminders.py` `send_due`, run by the quarter hour `send_council_reminders` job, sends each one for every council meeting it falls due for (`hub.officer_home.council_meetings_on`, both sources, ended or not), once per meeting date (`CouncilReminderSend`, claimed before the send and dropped when Discord fails or an email reaches nobody; one address that fails while others were reached is left to the Email Log). The post carries an enforced nonce (`discord_nonce`) so its one immediate retry after a timeout never posts twice. `is_due` skips a meeting whose send time came before the reminder's `updated_at`, which is also why migration 0327 stamps the defaults no earlier than 2026-12-18. Discord posts as the bot in #leadership-general with an @Leadership mention; email is `council.meeting_reminder`.
- `membership/needs_attention.py`: `RULES`; daily `check_needs_attention` job. Two rules must link to different places.
- `Guild.next_meeting_occurrence(sources)`: pass `NextMeetingSources.load(guilds)` on pages listing guilds.
- `membership/guild_invites.py`: `send_invites`, `invite_candidates`; nobody joins until they tap Join.
- `/api/v1/wiki/` (`api_views.WikiPageViewSet`, fog admins): writes through `WikiPage.objects.create_page` / `WikiPage.apply_edit`, bodies cleaned by `sanitize_wiki_submission`, images through `WikiPage.store_body_image`.
- `membership/vote_calculator.py` (`calculate_results`, called by `FundingSnapshot.take()`); `membership/cycle.py` (`get_cycle_context()`).
