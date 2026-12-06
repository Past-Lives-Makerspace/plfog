# billing app

Stripe tab billing system. Members accumulate charges on a tab; a management command batches and charges them.

## Models

| Model | Key fields | Notes |
|-------|-----------|-------|
| `BillingSettings` | charge_frequency, charge_time, default_tab_limit, default_admin_percent, max_retry_attempts, connect_platform_* | Singleton (pk=1); load via `BillingSettings.load()` |
| `Product` | name, price, guild FK | Purchasable item offered by a guild |
| `ProductRevenueSplit` | product FK, recipient_type, guild FK (nullable), percent | One row per recipient; per-product percents sum to 100% |
| `Tab` | member 1:1, stripe_customer_id, stripe_payment_method_id, is_locked | One per member; accumulates entries |
| `TabEntry` | tab FK, tab_charge FK (null=pending), amount, voided_at | Single line item; splits stored on `TabEntrySplit` |
| `TabEntrySplit` | entry FK, recipient_type, guild FK (nullable), percent, amount | Frozen split snapshot — reports SELECT from here |
| `TabCharge` | tab FK, status, amount, stripe_payment_intent_id | Batched charge — one per tab per billing cycle |
| `LateCancellationFee` | member FK, orientation_booking / reservation OneToOne (exactly one), amount_cents, status (unpaid / paid / waived / refunded), stripe_session_id, stripe_payment_id | A late self cancel's fee (#456). Never the tab: paid through a Stripe Checkout tagged `kind=late_cancel_fee`; `billing/late_fees.py` owns charge, checkout, mark paid, the block until paid and `waive` (guild staff, equipment managers or an admin forgive an unpaid fee). A paid fee is a `RefundableSource`: `PaymentRefund.late_fee` points at it and the Payments dashboard refunds it through `billing/refunds.py` |
| Orientation bill (#1111) | `membership.OrientationBooking` bill fields (`bill_amount_cents`, `billed_at`, `paid_at`, ...) | No model of its own: a bill is a completed booking (`membership/AGENTS.md`, Billing an orientation that already happened). `billing/orientation_bills.py` owns `send_bill`, the bill page's Checkout (`start_bill_checkout`, `kind=orientation_bill`, key `orientation-bill-<pk>-<attempt>`), `mark_paid` (the one money in hand transition, under the booking row lock: stamps `amount_paid_cents`, `stripe_payment_id`, `paid_at`) and `reconcile_landed_checkout`. `send_due_reminders` (#1120) is the daily reminder pass: 7, 14 and 30 days after `billed_at`, the latest step due only, decided under the booking row lock with `bill_reminder_step` saved first; the 30 day step also tells the orientor (`billing.orientation_bill_unpaid`). `webhook_handlers.handle_orientation_bill_checkout_completed` sits in the Checkout fan-in; a repeat is a no-op, while a payment with no bill, a second payment or one on a cancelled bill alerts through `membership.orientation_orphan_payment`. The booking webhook's `kind=orientation_booking` filter never sees a bill. Once paid it is a paid booking to every reader, and refunds through the existing orientation refund. The Payments panel, Reconciliation, payouts and the Stripe fee sync date orientation bookings by `OrientationBooking.money_at` (`paid_at`, else `requested_at`), so a bill counts in the month it was paid and falls due 48 hours after payment |
| `PayoutAccount` | member FK, stripe_account_id, livemode, status (needs info / on / paused) | A payee's Stripe Express account (#662). ID and status only: no bank, SSN or tax field exists anywhere. One row per member per Stripe mode, since a test `acct_` is not a live one. `billing/payouts.py` owns the switch (`BillingSettings.connect_enabled`, read by no charge path), the payee rule and the Settings, Payouts state; status arrives from `account.updated` on the second, Connected accounts webhook endpoint (same URL, its own secret) and on the return from signup |
| `Payout` | registration FK (one row per instructor, `payout_reg_payee_once`) / orientation_booking / reservation / cubby_payment OneToOne (exactly one source), payee, amount_cents, due_at, status (pending / sent / failed / owed at month end / taken back), owed_reason, stripe_transfer_id, attempt | One instructor, orientor or equipment manager share (#662; reservations #749, paid to the item's `Equipment.payee`, confirmed reservations only). A class's instructors split its instructor share evenly (#780, `reconciliation.split_evenly`, the first listed takes the odd cent): `reconciliation.class_payees` is the payees of the registration's rows in pk order once any exist, else the class's instructors as listed now, so the roster is read once, when the rows are made, and editing the list afterwards never moves a recorded share; rows made before #780 keep their one payee and the whole share. A registration's rows are always made together (`payouts.record_together` in one transaction; Mark paid on one instructor's part also makes the others' rows, as the send job would). Reconciliation lines carry a `LinePayout` per producer key (`TransactionLine.payouts`; `payout_parts` for the template, which names each instructor on a split line), and Mark paid, Undo paid and Mark all paid act on one share, `(source_kind, source_pk, payee_pk)` (`ShareKey`; a line's buttons post `payee`). `billing/payouts.py` `run_payouts` (the `send_payouts` job, every 15 min) records each share 48h after the first session or slot starts (or after payment if later), using `reconciliation.ShareSource` for the amount, and sends it with `source_transaction` and key `payout-<pk>-a<attempt>`. `goes_through_stripe` is the one rule (paid through Stripe, payee active before the payment, payouts on before it fell due) that the job, the Payouts tab and the Reconciliation split all read; `line_payouts` gives each Reconciliation line its `LineState` from it and the split is derived from those states, so the line and row badges (#905, `account_badge`) always agree with the columns. The split (#985) is Sent through Stripe, Owed now, Not yet due and Stripe retrying (`LineState`): a share paid by hand is Owed now once `Earning.due_at` has passed and Not yet due before that (a class with no sessions is Not yet due, undated). A Stripe share counts as Sent only once sent or in flight (due, PENDING or about to be recorded: Sending); before it is due it is Not yet due. A FAILED transfer is Stripe retrying, never Owed now, since the job keeps retrying it; `ReconciliationSnapshot.take` refuses dates that are not over yet (`SnapshotTooEarlyError`; the auto snapshot only runs for the month just ended), freezes the ledger first (recording and giving up failed transfers both for payments in its dates and for earlier payments that fell due in them) and then reads the results, so a snapshot counts them in Owed now. Pay exactly once: once a share is settled (`Payout.is_settled`: sent, counted in a snapshot's Owed now, or given up), `Earning.due_at` is the recorded `Payout.due_at`, so a moved session never re-dates it; before that a moved class, slot or reservation moves the due date with it, so nobody is paid for something not yet held, and `run_payouts` first re-dates every PENDING row not yet due and never tried (`refresh_unsent_due_dates`) so Stripe neither sends nor gives up a share early; a share a snapshot counted in Owed now carries `Payout.counted_owed_in` and is owed in that snapshot's dates only; a share Stripe gives up later carries `Payout.owed_since` and is owed in the dates of the give up (`LinePayout.owed_at`). Owed now groups by the window a share fell due in, whatever month it was paid; revenue, guild and Past Lives columns group by payment date. So a window also pulls in earlier payments that fell due inside it (`ReconciliationResult.due_earlier_lines`, shown under Transaction Detail), and a share paid in the window that fell due after it reads "Fell due ..., after these dates" and counts in no column. Snapshots freeze the split; one taken before #985 (no `owed_by_due` key) reads as everything owed, and its window's payments are never pulled into a later Owed now, since it already counted them. A rejected transfer retries daily, alerts admins once, and is owed by hand once its month is snapshotted. Paid by hand (#1249): an admin marks an Owed now share paid from Reconciliation (Mark paid on a Transaction Detail line, Mark all paid on a producer row for the chosen dates; `payouts.mark_paid_by_hand`, which re-reads each share and refuses all unless every one is `LineState.OWED`). It sets `Payout.paid_by_hand_at` and `paid_by_hand_by` on a row that stays OWED_MANUALLY (made then if payouts were off, with no invite), so `to_send` and `stale` never see it; it settles `due_at`, reads PAID_BY_HAND, and counts in the Paid by hand column of the dates whose Owed now it left (tab, print, CSV, and snapshots taken since, whose detail page shows the column when it is not zero; an older snapshot reads none). Mark all paid posts the lines its confirm named and is refused if Owed now changed since; a share another request marked or recorded first is refused too. Undo clears both fields. Cubbies (#979): a paid cubby invoice (`membership.CubbyPayment`) earns its frozen `payee` the guild percent of the cubby pair, due 48 hours after payment and sent from the invoice's charge; no payee, or a refunded payment (`stripe_refund_id` set, payee cleared), earns nobody anything, and a refund landing after the row was recorded makes it Nothing left to send. A cubby has no class date, so its due date never moves; it follows every #985 rule above like the other three sources |
| `PaymentRefund` sources | registration / orientation_booking / late_fee / reservation (exactly one, `ck_refund_one_source`) | `reservation` (#749) is a priced equipment reservation's payment, refunded automatically on decline and cancel by `membership.equipment.refund_if_paid`. Part 2: a Reservation source on the Payments panel (its own refund modal, `billing_reservation_refund`) and in the CSV, found by `charge.refunded` so a dashboard refund reconciles, reservation lines in reconciliation split by `BillingSettings.reservation_*_percent` (manager / guild / Past Lives, 70/15/15) |
| Cubby split (#979) | `BillingSettings.cubby_guild_percent` / `cubby_pl_percent` (85/15, a pair that must sum to 100, beside the triads on the Settings tab) | Reconciliation shows one Cubby line per paid cubby invoice: the guild share to the payee frozen on the payment (the Cubby Payees producer group, Sent through Stripe / Owed manually like the others), the rest to Past Lives; no payee keeps it all with Past Lives. Adjustments take `cubby` with the pair (`cubby_payee`, `pl`). `stripe_fees.paid_sources` reads cubby payments too |
| `StripeFeeRecord` | stripe_payment_intent_id (unique), livemode, stripe_charge_id, stripe_balance_transaction_id, account (active / previous), amount_cents, fee_cents, net_cents, refunded_cents, refund_fee_cents, available_on, stripe_payout_id, status (pending / recorded / not found), refresh_requested_at, read_started_at | What Stripe kept and paid out for one payment's charge (#984). Keyed by the PaymentIntent every source already stores, so no payment model has a fee column. `billing/stripe_fees.py`: payment and refund webhooks only add or refresh a pending row (no Stripe call, so an outage never blocks a payment; `livemode` comes from the event); the daily `sync_stripe_fees` job adds rows for paid Payments panel sources that have none (tab, class, orientation, reservation, late fee), reads each pending row that suits the current mode (a test mode run never reads live or unknown rows) on the active then the previous account, then matches available charges and refunds to payouts. Only a recorded row's amounts count: a pending one reads as unknown, never zero. A refund webhook stamps `refresh_requested_at` and the job stamps `read_started_at` before each read, both with the database's `Now()` so one clock decides; a read that started at or before the refresh writes nothing, so a refund landing mid read is never lost; `record()` writes only its own fields. A miss with no previous key, or no key at all for the mode, leaves the row pending uncounted, never not found; `--backfill` asks again about not found rows. Reconciliation's `TransactionLine.stripe_fee_cents` / `stripe_net_cents` come from it (refunds folded in; lines sharing a PaymentIntent split it by gross). The run fails, and Webmasters hear, when a Stripe read failed or a row has failed for 7 runs |
| `StripeFeeRefund` | record FK, status (succeeded / failed), stripe_refund_id (unique), stripe_balance_transaction_id, amount_cents / fee_cents / net_cents (signed, negative), available_on, stripe_payout_id, failure_balance_transaction_id, failure_* amounts (positive), failure_available_on, failure_payout_id | One settled refund's own balance transaction (#984), so it lands in the payout that really carried it. A refund that fails after settling keeps its debit and payout, is marked failed, and records Stripe's reversal credit with its own payout. Charge rows plus refund debits (`stripe_payout_id`) plus reversal credits (`failure_payout_id`) summed by payout give the bank deposit (disputes are not tracked). Upserted by refund id on each read, keeping stamped payouts; never deleted |
| `Credit` | unit (dollars / hours), amount (signed cents or minutes), equipment FK (hours only), member FK, kind, reservation FK, granted_by, note | One append only ledger for dollar credit and #787's hours credit on one item (#1490 part 1). Constraints: no line of zero (`ck_credit_nonzero`); a dollar line has no item and an hours line has one (`ck_credit_unit_item`). Reads on `CreditQuerySet` take one unit; hours reads and writes are documented in `membership/AGENTS.md` (Hourly credit). No dollar line is written yet |
| `PaymentRefund.share_decision` | take back / Past Lives covers / not asked, share_reversed_cents, stripe_transfer_reversal_id, share_reversal_error | #662 part 3. Refunding a payment whose share was already sent requires the choice on both refund forms (`RefundShareDecisionForm`; one choice names every instructor whose part was sent, #780). On success `payouts.settle_refund_share` reverses this refund's portion of each sent share (key `payout-reversal-<refund pk>-<payout pk>`, looked up first since keys expire), records each as a `ShareReversal` (refund, payout, `trr_` id, cents) so a retry after one part landed reverses only the rest, and marks each `Payout` Taken back; `stripe_transfer_reversal_id` (the first reversal, or `none`) closes the refund once every part is done; a refusal falls back to Past Lives covering it with one alert; refunds nobody was asked about (dashboard, automatic orientation refund) record Not asked. Reconciliation flags every refund where the payee kept a sent share |

## Revenue split

Each `Product` has 1+ `ProductRevenueSplit` rows that name a recipient (Admin or a Guild) and a percentage. Per-product percentages must sum to exactly 100%, validated in `ProductForm.clean()`.

When a `TabEntry` is created via `Tab.add_entry()`, the splits are frozen onto `TabEntrySplit` rows by `TabEntry.snapshot_splits()`. Reports SELECT directly from `TabEntrySplit` — never recomputed.

Penny rounding: each split's amount is `round(entry.amount * percent / 100, 2, ROUND_HALF_UP)`. The row with the largest percent absorbs the +/-1c remainder so the children sum exactly to the entry total.

Guild payouts are reconciled manually via the admin Reports page — no automated Stripe Connect transfers. Instructor and orientor shares are moving to Stripe Connect Express (#662); guild shares stay manual.

## Who sees what on Payments and Reports (#1294)

Payments (the dashboard's Payments tab) and Reports (its Reconciliation tab) are one set of pages for everyone, narrowed on the server by `billing/scope.py`'s `PaymentsScope`, never by hiding columns:

- **Admins** see everything, and the tab is Reconciliation with every control. **Billing Administrators** see every payment on Payments, as before; Reports is scoped for them like anyone else (`PaymentsScope.for_request(request, reports=True)`), so one who runs nothing is still refused Reconciliation.
- **Guild leads and staff** (`manageable_guilds`) see their guilds' class registrations, orientation bookings (`OrientationBooking.guild`), equipment reservations and their late fees (the item's guild), cubby invoices (the unit's guild; Payments lists them for everyone since #1294, a refunded one as Refunded with no refund action, since cubby refunds stay in the Cubbies manager) and My Tab purchases of their products (a `TabEntrySplit` naming the guild). A tab charge bundles a member's whole cycle, so a scoped viewer gets one row or line per purchase (`payments_panel._tab_entry_rows`, `PaymentsScope._tab_entry_lines`), never the charge.
- **Instructors** (an instructors row on any class) see every registration of every class they teach, with their own part of its instructor share (#780: the instructors split it evenly; 0 on a share recorded before they joined the class). A lead who teaches sees the union.

`PaymentsScope.restrict(kind, queryset)` is the one filter, read by every ledger source and by `scope_reconciliation`, which keeps the viewer's lines (each with `TransactionLine.viewer_share_cents`), their own recipient rows only (Past Lives dropped) and recomputes the totals. A scoped viewer gets the Payments and Reports tabs alone (`views._DashboardTabs`; Overview and Open Tabs list every tab), no refund control, and on Reports no snapshots, adjust, mark paid, payouts needing attention or unassigned banners. `hub.view_as.payments_access_required` gates the read only Payments views and `reports_access_required` the Reconciliation table, CSV and print; every money changing endpoint keeps its own stricter decorator, so a scoped viewer's POST answers 403. There is no guild filter, so a crafted `?guild=` changes nothing.

## Tab Flow

1. Member adds payment method → `Tab.set_payment_method()` attaches to Stripe customer
2. Entries accumulate via `Tab.add_entry()` (race-safe with `select_for_update`). Snapshots `TabEntrySplit` rows onto each entry.
3. `bill_tabs` management command: for each tab with pending entries, creates ONE `TabCharge` with the sum of all pending amounts → calls `TabCharge.execute_stripe_charge()`
4. Webhook handlers update charge status on Stripe events
5. On failure: `BillingSettings.max_retry_attempts` retries, then `Tab.lock()`

## Single Stripe Account

All charges route through one platform Stripe account — credentials live on `BillingSettings` (encrypted). No per-guild Stripe accounts, no destination charges, no direct-keys Checkout. This was simplified in v1.5.0.

**Previous account (#702).** Payments made before the switch to the Past Lives Member Portal account live on PLM FOG. `BillingSettings.previous_*` / `test_previous_*` hold its secret key and webhook secret; `stripe_utils._on_owning_account` retries a refund, refund list or Checkout Session retrieve/expire on it once when the active account answers `resource_missing`, and `construct_webhook_event` tries its webhook secret last. Creation calls never fall back. The Stripe tab's "Put new account credentials" modal (`NewStripeAccountForm`, `billing_switch_stripe_account`) calls `BillingSettings.switch_to_new_account`, which moves the current mode's secret key and webhook secret into Previous account in one transaction; the normal save never moves credentials. Once PLM FOG closes, remove those fields, the "Previous account" block in `stripe_utils.py` the Stripe tab's Previous Account section and the switch modal in one PR.

**Prereq**: `Tab.can_add_entry` requires a saved payment method on file. Off-session PaymentIntents don't work without one.

## Exceptions (billing/exceptions.py)

- `TabLockedError` — tab is locked (failed payment)
- `NoPaymentMethodError` — no payment method on file
- `TabLimitExceededError` — entry would exceed `Tab.effective_tab_limit`

## Stripe Utils (billing/stripe_utils.py)

Thin wrapper around stripe SDK. All functions use the single platform Stripe client (`_get_stripe_client()`).

- `create_customer()` — creates Stripe customer
- `attach_payment_method()` / `detach_payment_method()`
- `retrieve_payment_method()` → `{id, last4, brand}`
- `create_payment_intent()` — standard off-session PaymentIntent (the only charge path)
- `create_setup_intent()` — for collecting payment method without charging
- `create_checkout_session(hold_only=True, hold_note=...)` — manual capture, orientations only (#1128); `retrieve_payment_intent()`, `capture_payment_intent()` and `cancel_payment_intent()` read, charge and release that hold (no idempotency key: the caller reads the PaymentIntent back after an error). See `membership/AGENTS.md`, Card holds on paid orientations
- `construct_webhook_event()` — verify incoming Stripe webhook
- Cubby rentals (#978): `create_subscription_checkout_session()`, `retrieve_subscription()` (a plain dict; the period end is the item's), `move_subscription_card_to_customer()`, `update_subscription_amount()`, `set_subscription_cancel_at_period_end()`, `cancel_subscription()`, `create_payment_method_portal_session()` (Billing Portal on Update Payment Method) and `invoice_payment_intent()` (an invoice's payment intent is in its payments list, not on the invoice). `membership/cubby_rentals.py` is the caller.
- `create_setup_intent()` tags `metadata.kind = "tab_payment_method"`, and `setup_intent.succeeded` saves a card onto the Tab only for those: the Billing Portal collects a cubby rental's card with a SetupIntent on the same customer, and it must not replace the My Tab card
- `verify_platform_credentials()` — test a pasted platform secret key from the Settings tab
- `retrieve_charge_settlement()` — a PaymentIntent's fee, net, availability and refunds from whichever account holds it; `None` when neither does (#984)
- `iter_paid_payouts()` — each paid payout on one account with its balance transaction ids (#984)

### Encryption key

The Fernet encryption key (`STRIPE_FIELD_ENCRYPTION_KEY`) encrypts `BillingSettings.connect_platform_secret_key` and `connect_platform_webhook_secret`. Generate with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set on local, Hetzner, and Render. **Losing this key bricks the stored Stripe credentials.**

## URLs (prefix: /billing/)

- `payment-method/setup/` → renders Stripe Payment Element iframe
- `api/setup-intent/` → AJAX endpoint returns client_secret
- `payment-method/confirm/` → saves PM to Tab
- `payment-method/remove/` → detaches PM
- `webhooks/stripe/` → handles payment_intent.succeeded/.payment_failed, the Checkout fan-in, and the cubby subscription events (`invoice.paid`, `invoice.payment_failed`, `customer.subscription.updated` / `.deleted`, #978)
- `admin/dashboard/` → multi-tab payments page: admins and Billing Administrators see everything; guild leads, staff and instructors their own money (#1294, Who sees what above)
- `admin/add-entry/` → admin add-charge-to-tab
- `admin/connect-platform/test/` → AJAX verify pasted platform secret
- `admin/connect-platform/save/` → persist platform credentials
- `payouts/start/` → POST: Stripe Express signup (Set up payouts, Finish setup, Fix in Stripe)
- `payouts/return/` → Stripe's return and refresh URL: reads the account back, lands on Settings, Payouts
- `payouts/dashboard/` → single use login link to the payee's Express dashboard

## Management Command

`billing/management/commands/send_payouts.py` — records and sends due instructor and orientor shares; idle while payouts are off.

`billing/management/commands/sync_stripe_fees.py` — the daily fee, net and payout fill (#984). `--backfill` matches payouts over all history instead of 35 days, asks Stripe again about not found payments, and lists, by source kind and pk, every paid payment neither Stripe account holds. Safe to rerun.

`billing/management/commands/send_orientation_bill_reminders.py` — the daily orientation bill reminders (#1120): `orientation_bills.send_due_reminders`, at most one reminder per unpaid bill per run. Safe to rerun; switch it off on Automations.

`billing/management/commands/bill_tabs.py` — creates one `TabCharge` per tab with pending entries and executes the Stripe charge. Run on schedule per `BillingSettings.charge_frequency`.

## Factories

`tests/billing/factories.py` — `TabFactory`, `TabEntryFactory`, `TabEntrySplitFactory`, `TabChargeFactory`, `ProductFactory`, `ProductRevenueSplitFactory`, `BillingSettingsFactory`.
