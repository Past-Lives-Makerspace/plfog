# hq app

The Holiday Bizarre HQ: one hub page per event (hero band, goal chips, door cards). The doors are RSVP (the event page), Volunteer Sign-up, Vendor Tables and the PL Ledger (budget, drink sales, running tally and goals, door clicker, launch checklist, staff time, guild demos).

## Modules

- `hq/access.py`: the gate (`hq_gate`, `may_run`, `runs_hq`, `can_run_hq`, `officers`).
- `hq/services.py`: all logic and every figure. `hq/forms.py`: forms, `checked_receipt`, the stale-check bases, `RESERVED_SLUGS`.
- `hq/exports.py`: streamed CSVs, formulas neutralised.
- `hq/vendor_import.py`: Vendor Tables CSV import. `hq/vendor_discord.py`: Check Discord.
- `hq/holiday_bizarre.py`: seed content and page copy as data, no ORM.
- `hq/signals.py`: `post_delete` on `LedgerEntry` deletes its receipt file.

## Who

- **Admins and every ACTIVE guild officer run the whole HQ; nobody else.** An officer is an ACTIVE member who leads or staffs any guild (`Member.staffed_guilds`); there is no role or capability for it. It is read per request.
- `hq_gate(kind=None)` is the one decorator on **every** HQ view. With `kind` it resolves the hub by slug and its card of that kind (404 if missing) and calls `view(request, hub=, card=, ...)`.
- **Render by the effective role, act by the actual one** (`may_run`): GET/HEAD/OPTIONS ask `runs_hq` (`request.view_as`), so an admin previewing as a member sees that member's answer; every other method asks the actual role, so a preview never grants or revokes. `may_run` is also the gate for the Council Meeting notes on Home's Guild Officers tab; changing it changes both.
- **Everyone else**: signed out goes through login and back; signed in without access gets the themed 404, never a 403, so the HQ never reveals itself. Guest accounts are never ACTIVE, and `core.middleware.MemberLockoutMiddleware` keeps them off `/hq/`.
- **Hidden** (`HubCard.is_hidden`) is a staging marker, not a gate: everyone who runs the HQ sees and opens a hidden card. `card_or_404` 404s only a kind the hub lacks; `_door_urls` ignores the flag.
- **Sidebar**: `hub.context_processors._hq_nav` shows the entry to whoever runs the HQ (effective role) via `hub/partials/_sidebar_hq_link.html`. Spec: `tests/hq/sidebar_spec.py`.
- `/hq/` lands on the open hub (`EventHub.is_open`, one at a time), else the newest closed hub, else `hq:setup`. Closed hubs stay reachable so one can be built before it opens.

## Models

| Model | Notes |
|-------|-------|
| `EventHub` | `event` (`CommunityEvent`, SET_NULL; page renders without one), `hero_image`, `is_open` (one open at a time, `objects.open()`). `seed_default_cards()` returns a `CardSeed`. |
| `HubCard` | `kind` (`rsvp`, `volunteers`, `vendor_tables`, `ledger`, `placeholder`; one of each live kind per hub), `is_hidden`. `url`: the event page with `?from=hq` (`HQ_MARKER`) for `rsvp`, the door's `hq:` page, blank for a placeholder. |
| `HubGoal` | `kind` (`manual`, `rsvps`, `volunteer_spots`, `member_tables`, `event_cash`, `guilds`), `target` (0 renders a plain count), `current_value` (manual only). `services.goal_rows(hub)` in a fixed number of queries. |
| `VolunteerShift`, `ShiftSignup` | Shifts by `phase`; `objects.with_counts()` annotates `filled`. A sign-up's `email` is lowercased and unique per shift (`uq_shiftsignup_shift_email`); its `member` records who was signed in, never the key. |
| `VendorTable` | One table request; `status` (`VendorTableStatus`), `updated_at` (the row's stale stamp). `VendorSetup` labels lazily read `holiday_bizarre.VENDOR_SETUP_WINDOWS` because that module imports this one. |
| `VendorFloor` | `capacity` (null until mapped), `discord_channel_id` (blank hides Check Discord). |
| `VendorDiscordDecision` | A Discord post added or skipped; `uq_vendordiscord_hub_msg`, so it is never listed again. |
| `LedgerSettings` | Approval and drink prices. `services.ledger_settings` returns an unsaved default until the first save, so a GET never writes. |
| `BudgetLine` | `category` (`BudgetCategory`), `updated_at` (stale stamp). Coverage is never stored; `ledger_band` sums entries. |
| `LedgerEntry` | `line` is RESTRICT: a line with entries cannot be deleted alone, but the hub cascade still works (PROTECT would block it). `ck_ledgerentry_amount` > 0; `ck_ledgerentry_receipt` forbids a receipt on a sponsored gift. A replaced file is deleted in `transaction.on_commit`. |
| `BarSale` | `source` quick or batch; `ck_barsale_qty_or_amount`, `ck_barsale_caps`. |
| `DoorCount` | Append-only; `delta` in `DOOR_STEPS` (`ck_doorcount_delta`). Walk-ins are the sum floored at zero. |
| `LaunchTask` | `link` renders (`href`) only for http/https; `updated_at` stale stamp. |
| `StaffTime` | `hours` 0.25 to 24 in quarter hours (`ck_stafftime_range`); `member` set when Who matches an officer's display name. |
| `GuildDemo` | `guild` is **PROTECT** (guilds retire by `is_active` or soft delete); `uq_guilddemo_hub_guild`. |

## Seed command

`manage.py seed_holiday_bizarre [--event <pk>] [--dry-run]` writes `holiday_bizarre`'s hub, doors, goals and shifts; the same `seed()` runs behind Load Lee's HQ at `/hq/new/` (`hq:setup`), which is how production gets it. A command, never a migration (STANDARDS §3 and §10). `--event` must name a PUBLISHED `CommunityEvent`.

Rules (spec: `tests/hq/seed_spec.py`, `tests/hq/edit_spec.py`):
- Idempotent and never overwrites an admin's edits: everything is written on create only.
- Doors: `EventHub.seed_default_cards()`, also run by **Update the doors** (`hq:doors_update`) under a row lock on the hub. A live door is found by kind; a placeholder with a built door's title is converted in place (pk, hidden flag, order kept). Placeholders are made only on a hub with no cards, so a deleted one stays deleted. Edited words are kept.
- Goals: `services.seed_goals(hub)`. Counted goals are keyed by kind and topped up when missing; manual goals are made only on a hub with no goals. While a hub has no `event_cash` goal, `_adopt_raised` converts one typed-in Raised goal in place, so it is never doubled. A deleted counted goal comes back on the next run (accepted).
- Shifts are made only on a hub with no shift.

The HQ has no Help Center guide and no `hq.*` help keys. The retired `holiday-bizarre-hq` slug stays in `LEGACY_SLUG_MAP` (`membership/help_content.py`) so `seed_help_center` unpublishes it; never add it back to `ARTICLES`.

`hq.forms.RESERVED_SLUGS` keeps `new` from being a hub slug, because `new/` routes before `<slug>/`.

## Every door connected

A figure lives on one door. Every other door, the goals and the ledger read it from its one source function in the same request and link to its door via `views._door_urls`. **No copy is ever stored**; each source is the only place its figure is computed.

| Figure | Source (`hq.services`) |
|--------|--------|
| Cash goal target | `cash_goal(hub)` (the `event_cash` goal, else one labelled Raised, else a manual money goal, else `DEFAULT_CASH_GOAL`) |
| Confirmed vendor tables | `vendor_band(hub).confirmed` |
| People going | `rsvp_count(hub.event)` (the event's `rsvp_people_count`) |
| Attendance | `attendance(hub)`: `checked_in_people` plus `walk_ins`, against `goal_target(hub, "rsvps")` |
| Volunteer spots | `volunteer_band(hub).filled` |
| Bar sales and profit | `bar_totals(hub, settings, cost_cents=)`, `bar_sales_cents(hub)` |
| Bar cost | `LedgerBand.bar_cost_cents`, `bar_cost_cents(hub)`: paid on **Drinks lines only**, net of refunds, never below zero |
| Approval used and left | `ledger_band(hub)` |
| Event cash (Raised) | `event_cash(hub)`: the bar's sales, whole dollars rounded down |
| Guild demos | `guild_demo_totals(hub)`, `guilds_with_demos(hub)`; only live guilds count (`_LIVE_GUILD`: active and not soft deleted) |
| Staff time | `staff_totals(hub, cash_cents=)` |
| Launch checklist | `launch_totals(hub)` |

`services.door_figures(hub, band, settings)` gathers the ledger's figures in a fixed set of queries. Every htmx answer that moves a figure goes through `views._figures_answer` (`partials/_ledger_figures_oob.html`), each part out of band in a `<template>`. A refused save sends none. Spec: `describe_the_figures_out_of_band` in `tests/hq/ledger_tally_spec.py`.

## Volunteer sign-up

- Identity on the sheet is the **email in Your Info**, by design: `VolunteerInfo` in `request.session["hq_volunteer"]`; `person_for(request, member)` falls back to the member's details. A member who types another email acts on that email's sign-ups.
- `sign_up(shift, person, member=)` locks the shift and raises `AlreadySignedUp` / `ShiftFull`; `remove(shift, email)` raises `NotSignedUp`.
- Sign-ups with no member are rate limited under `core.abuse_limits` (`RATE_SCOPE` `hq_signup`, `rate_key`); the info form's `website` honeypot reports success and saves nothing.
- htmx answers use `partials/_shift_answer.html` (row plus band out of band with a toast); a plain post redirects with a message. The roster CSV link is registered in `tests/download_links_lint_spec.py`.

## Vendor Tables

- `add_vendor_table` makes a request `waitlist` when the map is set and full, else `requested`.
- **Rows autosave; there is no Save button.** Controls carry `form="hq-vt-row-{pk}"` (a form cannot wrap a `<tr>`); the form has `hx-trigger="change from:closest tr"`, `hx-sync="this:queue last"`, `hx-swap="none"`. The answer (`partials/_vendor_row_answer.html`) is **all out of band** so a box being typed in is never replaced: the state slot (`partials/_vendor_row_state.html`, carrying the `updated_at` stamp) and the band.
- **Stale check**: a save whose stamp differs from the database (or has none) is refused whole under a row lock, and the whole row comes back as stored with `VENDOR_STALE_SAVE`.
- The guild select uses one `active_guilds()` read per page.
- The CSV (`stream_vendor_tables_csv`, `VENDOR_TABLES_CSV_HEADERS` from `vendor_import.COLUMNS`) must import back unchanged.
- Spec: `tests/hq/vendor_tables_spec.py`; browser: `tests/e2e/hq_vendor_row_save_spec.py`.

**Import CSV** (spec `tests/hq/vendor_import_spec.py`, `tests/e2e/hq_vendor_import_spec.py`):
- `read_csv` refuses a file whole: over `MAX_IMPORT_BYTES`, not UTF-8, a NUL byte, semicolon-separated (`SEMICOLONS`), bad quoting, or over `MAX_IMPORT_ROWS`.
- `parse_rows(rows, guilds=)` is pure. Headers match case- and space-insensitively; no Name column raises `ImportRefused`. Values are read loosely but **never guessed**: an unclear guild, size, status, setup day or date is a reported `ImportProblem`.
- `normalise` (NFKC, casefolded) is the match key; `clean` is what gets stored (no NFKC).
- `apply_upload` runs in one transaction under `hub_lock` (the hub row, then its tables; locking tables alone lets two imports add the same name twice). A matched row sets only non-blank values, never renames, and is not saved when nothing differs (keeps the stale stamp). Nothing is ever deleted.

**Check Discord** (spec `tests/hq/vendor_discord_spec.py`, `tests/e2e/hq_vendor_discord_spec.py`):
- A button an officer presses: no schedule, no LLM, nothing written to Discord. The channel id is set on the page by hand; never put a production id in code.
- `vendor_discord.read_channel` is the only network call, under one `READ_SECONDS` deadline. A failure raises `DiscordUnreadable` with a user-facing message, never a 500. Specs patch `vendor_discord.read_channel`; views call it through the module so the e2e live server takes the patch.
- `new_posters` drops bots and system messages, decided posts, anyone once added (by Discord id) and anyone already matching a table of any status.
- The read is kept in the shared cache (`keep_discord_read`, `DISCORD_READ_SECONDS`). **Add and Skip never read Discord**: they act on `kept_discord_read`; with none, or another channel's, they write nothing (`DISCORD_STALE`). Both run `_claim_poster` under `hub_lock`; the second of two presses raises `DiscordPosterGone`, backed by the unique constraint.

**Member contacts** (`services.fill_vendor_contacts(tables, *, save=True)`; spec `tests/hq/vendor_member_contacts_spec.py`):
- A row that matches exactly one ACTIVE member (Discord handle first, then preferred or legal name via `normalise`) gets that member's email, phone and handle copied into **blank boxes only**; a filled box and the name are never changed. A key shared by two active members matches nobody.
- `bulk_update` skips `auto_now`, so a saved fill sets `updated_at` itself; otherwise an open page's next autosave would blank the fill.
- Add, Discord Add, the autosave and import all fill. The autosave answer sends each filled box back out of band as its `<input>` alone.

## PL Ledger

Pages: `hq:ledger`, `hq:ledger_receipts` (a printable page; print rules scoped to `body:has([data-hq-receipts])`). Specs: `tests/hq/ledger_spec.py`, `tests/hq/ledger_money_spec.py`, `tests/hq/ledger_tally_spec.py`. The page and every answer are pinned to fixed query counts as rows grow.

**Stale saves** (every editable row and settings form):
- Budget lines, launch tasks and guild demo rows carry `updated_at`; a save from an older page or with no stamp is refused whole under a row lock (`LINE_STALE_SAVE`, `LAUNCH_STALE_SAVE`, `GUILD_STALE_SAVE`) and the row comes back as stored.
- The approval and drink prices carry the figures they rendered as hidden `seen_*` fields (`_SeenFigures`, `_SeenText`); `services.save_ledger_figures` compares under a row lock, writes only its own fields and makes the row only when the save goes ahead (`SETTINGS_STALE_SAVE`, `APPROVAL_STALE_SAVE`). A missing seen field never matches.

**Budget and entries**:
- A GROUP BY query must spell out its order; `Meta.ordering` does not reach it.
- `services.delete_budget_line` refuses a line with entries by name, locking the line first; a racing `RestrictedError`/`IntegrityError` gets the same refusal.
- Receipts: no `capture` attribute on the input (it would block PDFs). `forms.checked_receipt` accepts a PDF or an image in `RECEIPT_IMAGE_TYPES`; a sponsored entry with a file is refused (`ReceiptNotTaken`). Upload forms are multipart plain posts (`hx-boost="false"`).
- The receipt zone script is `partials/_ledger_zone_script.html`, included in the entries partial so it rebinds after an out of band swap.
- Copy board summary finds its box by `[data-hq-lg-summary-box]`, never an Alpine ref, because the box is swapped out of band. Change the approval stays outside `partials/_ledger_board_figures.html` so a swap never resets a half-typed approval.
- Money fields cap at `LEDGER_MAX_DOLLARS` (cents columns are Postgres integers).

**Drink sales**:
- A +1 tap (`log_quick_sale`) is one `BarSale` at the hub's price by the actual member. The form uses `hx-disabled-elt` so a double tap is one sale; Paid by is never swapped.
- **Undo last** (`undo_quick_sale`) removes only the signed-in organiser's own newest quick sale, under a row lock; never someone else's, never a batch.

**Door clicker, launch, staff, guilds**:
- `count_at_door` appends a `DoorCount` under a lock on the hub row and refuses Undo 1 at zero, writing nothing. Buttons use `hx-disabled-elt`.
- The Guest list link (`hub_admin_event_guests`) shows only when `has_events_admin_access` by the actual role.
- `add_guild_demo` and `add_every_active_guild` take the hub row lock; a duplicate raises `GuildAlreadyListed` (toast, never a 500), including an `IntegrityError` caught in a savepoint.
- Counts in words go through `services._plural` and hours through `models.hours_words`.

## Views and URLs

All under `/hq/`, all behind `hq_gate`, all named `hq:<name>`. POST views are `require_POST`; `vendor_discord_check` is `require_GET`. A row pk from another hub is a 404.

| Area | URL names |
|------|-----------|
| Hub | `index`, `setup` (`new/`), `page`, `edit` (goals formset at `#hq-edit-goals`), `hero_delete`, `doors_update`, `card_edit`, `card_move` |
| Volunteers | `volunteers`, `volunteer_info`, `shift_signup`, `shift_remove`, `volunteer_roster_csv` |
| Vendors | `vendors`, `vendors_csv`, `vendor_add`, `vendor_import`, `vendor_edit`, `vendor_delete`, `vendor_floor`, `vendor_discord_check`, `vendor_discord_add`, `vendor_discord_skip`, `vendor_discord_channel` |
| Ledger budget | `ledger`, `ledger_csv`, `ledger_receipts`, `ledger_approval`, `ledger_line_add`, `ledger_line_edit`, `ledger_line_delete`, `ledger_entry_add`, `ledger_receipt`, `ledger_entry_delete` |
| Ledger bar | `ledger_bar_quick`, `ledger_bar_undo`, `ledger_bar_batch`, `ledger_bar_prices`, `ledger_bar_delete`, `ledger_bar_csv` |
| Ledger team | `ledger_door`, `ledger_people_csv`, `ledger_launch_add`, `ledger_launch_edit`, `ledger_launch_delete`, `ledger_staff_add`, `ledger_staff_delete`, `ledger_staff_csv`, `ledger_guild_add`, `ledger_guilds_add_all`, `ledger_guild_edit`, `ledger_guild_delete` |

Templates in `templates/hq/`, styles in `static/css/hq.css`. Volunteer, vendor and ledger rules stay scoped under `.pl-hq-vol`, `.pl-hq-vt` or `.pl-hq-lg`. Specs in `tests/hq/`.
