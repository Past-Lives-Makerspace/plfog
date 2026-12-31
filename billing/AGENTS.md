# billing app

Stripe money: tabs, refunds, late fees, fines, orientation bills, payouts (Connect Express), fee records, credit, gift certificates, Payments and Reconciliation.

## Models (`billing/models.py`)

| Model | Notes |
|-------|-------|
| `BillingSettings` | Singleton; `BillingSettings.load()`. Stripe credentials (encrypted), tab schedule and limits, split percents, `connect_enabled` (payouts switch), `gift_certificates_enabled` |
| `Product`, `ProductRevenueSplit` | A guild's purchasable item; split rows per recipient sum to 100% (`ProductForm.clean`) |
| `Tab` | One per member; `use_credit` (default on), `is_locked`; `charge_preview()` plans the next charge as `bill_tabs` would |
| `TabEntry`, `TabEntrySplit` | A line item; its split is frozen onto `TabEntrySplit` at creation. Reports SELECT the frozen rows, never recompute |
| `TabCharge` | One per tab per cycle. `amount` is Decimal dollars; `amount_cents` is the one boundary to cents (`dollars_to_cents`); `credit_cents` paid by credit, `card_cents` charged by Stripe |
| `PaymentRefund` | Exactly one source: registration, orientation_booking, late_fee, reservation, sale or fine (`ck_refund_one_source`; a piece sale's is a Stripe dashboard refund, #1744). `credit_cents` is the credit part of `amount_cents`, `card_cents` the rest. `share_decision` records what happened to a sent payout share |
| `TransactionAdjustment`, `ReconciliationSnapshot` | Reconciliation edits; frozen months |
| `LateCancellationFee` | A late self cancel's fee on one orientation booking or reservation. Never on the tab |
| `Fine`, `FineSplit`, `FineRecompense` | A fine under the Fines Policy (#1676), who its money goes to, and work agreed on instead of paying it. The lines always sum to `amount`; `sent_at` set means the notice went out and the fine stands; `invoiced_at`, `paid_at` and `paid_cents` are its payment |
| `PayoutAccount` | A payee's Stripe Express account per Stripe mode. ID and status only: no bank, SSN or tax field exists anywhere |
| `Payout`, `ShareReversal`, `PayoutTransfer` | A payee's share of one source; its reversals; its credit parts and a second card charge's part (`payment_intent_id`, no certificate) |
| `StripeFeeRecord`, `StripeFeeRefund` | Stripe's fee and payout per charge and per refund |
| `Credit` | Append only ledger of dollar and hours credit; FROZEN lines take a reversed certificate's money out of reach |
| `TourCredit` | $50 owed to a new member's tour guide or referrer (#1311): one per `new_member` and `kind` (`tourcredit_one_per_kind`). Not `Credit`: never a balance |
| `GiftCertificate` | A bought certificate, `source` portal or Gift Up (#1931); code issued on payment, or kept from Gift Up; `frozen_at` once its payment was disputed or fully refunded |
| `GiftCertificateResend` | One time staff sent a certificate's email again (#1932): who, when, to what address, and whether it went out |
| `StripeAccount` | A guild's own Stripe account for its cubby rentals |

## Modules

| Module | Owns |
|--------|------|
| `stripe_utils.py` | Every Stripe call. `Account` is one account plus its key: `platform_account()`, the previous account, or `guild_accounts()` |
| `webhook_handlers.py` | Stripe event handlers, including the Checkout fan-in |
| `late_fees.py` | Late fee charge, Checkout (`kind=late_cancel_fee`), mark paid, block until paid, `waive` |
| `fines.py` | Fines (#1676): work instead of payment, the booking an unpaid one closes, the policy's amounts and splits (`split_fine`, `NAMED_FINES`), every move between states, who may see, approve and decide, the invoice, Checkout (`kind=fine`) and `mark_paid` |
| `orientation_bills.py` | Bills for completed orientation bookings (no model; fields on `membership.OrientationBooking`). `mark_paid` is the one money in hand transition, under the booking row lock. `send_due_reminders`: 7, 14, 30 days after `billed_at`, latest step only. A bill below the type's fixed price is recorded as a discount of kind `bill` (#1856) |
| `refunds.py` | `issue_refund` |
| `payouts.py` | `run_payouts`, `goes_through_stripe`, `line_payouts`, `mark_paid_by_hand`, `send_credits_through_stripe`, `settle_refund_share`, `record_together` |
| `reconciliation.py` | Reconciliation lines and results (`TransactionLine`, `ReconciliationResult`, `LineState`, `ShareSource`, `class_payees`, `split_evenly`, `gift_credit_summary`) |
| `stripe_fees.py` | Fee records: `note_event`, `paid_sources` |
| `credit_spend.py` | `plan_spend`, `hold_for_registration`, `release_registration_hold`, `retake_for_paid_registration`, `give_back`, `paid_parts` |
| `gift_certificates.py`, `gift_certificate_views.py` | `mark_issued`, `redeem`; buy pages |
| `scope.py` | `PaymentsScope`: who sees which payments |
| `dashboard.py` | What the Payments Dashboard's money tabs share (#1897): `DashboardPeriod` (month, or start and end; this month ends today), `period_bar`, the tiles (`MoneyTile`) |
| `payments_panel.py` | The Payments tab: `build_payments_ledger`, its CSV |
| `transactions_panel.py` | The Transactions tab (#1897): `Filters`, `build_transactions`, its CSV. Lists the engine's lines and works out nothing |
| `transaction_page.py` | A transaction's own page (#1897): `build_transaction_page`, one page object for the page, its refresh and its print sheet |
| `statement_page.py` | A guild's or person's statement (#1897): `build_statement`, one object for the page, its refresh and its print sheet |
| `ledger_search.py` | `LedgerSearch`: the one search rule of Payments and Transactions |
| `tour_credits.py` | Tour and referral credits (#1311): `record_tour_credits` (the task `Member.save` queues the first time a row is Active, read off `Member.became_member_at`), `due_credits`, `find_tour` (email or account, else full name or phone), `find_referrer` (exactly one active member), `credit_member` |
| `exceptions.py` | `TabLockedError`, `NoPaymentMethodError`, `TabLimitExceededError` |

## Tabs

1. A member saves a card (`Tab.set_payment_method()`). `Tab.can_add_entry` requires one: off session PaymentIntents fail without it. `create_setup_intent()` tags `metadata.kind = "tab_payment_method"`, and `setup_intent.succeeded` saves a card onto the Tab only for those.
2. `Tab.add_entry()` (race safe, `select_for_update`) adds an entry and freezes its splits (`TabEntry.snapshot_splits()`). Each split is `round(amount * percent / 100, 2, ROUND_HALF_UP)`; the largest percent absorbs the +/-1c remainder so splits sum to the entry. Several entries at once go inside `Tab.adding_together(total)`: all of them or none (#1908).
3. `bill_tabs` makes ONE `TabCharge` per tab with pending entries and calls `TabCharge.execute_stripe_charge()`. While `Tab.use_credit` is on, dollar credit comes off first: the balance is read under the member's row lock (after the tab's) and the SPENT lines (`Credit.tab_charge`) are written in the same transaction that makes the charge, so a rerun spends nothing twice. The card pays the rest (0 or at least $0.50); a charge credit fully covers succeeds with no Stripe call. Key `tab-charge-<pk>`.
4. A failed card keeps its credit; retries charge `card_cents` only. After `BillingSettings.max_retry_attempts`, `Tab.lock()` and `TabCharge.gave_up_at` is stamped; the Gift Credit card counts that credit as spent from then, never again on a later success. There is no tab refund.

Guild shares of tab revenue are paid by hand from Reports; only instructor, orientor, equipment manager, cubby payee, artist and fine payee shares go through Stripe Connect.

## Fines (`Fine`, #1676)

Built to Fines & Remediation Charges Policy v1.0.0. Paid from an emailed invoice through Stripe Checkout, never the tab or credit. One payment per fine: there are no payment plans.

- States: draft, then sent (or awaiting approval, approved, then sent), contested, decided (`uphold`, `reduce`, `void`). A sent fine may instead be cancelled (`cancel`) by its writer or an admin before the deadline, never once contested. Each move in `billing/fines.py` locks the row and reads the state again.
- `split_fine` is the only place a fine is added up: the form's live amount posts to `hub_fine_preview`, which calls it. `save_draft` rewrites the `FineSplit` rows; the notice freezes them and stamps `original_amount`. A reduction cuts every line in proportion (`reduced_amounts`).
- `submit` sends the notice (`billing.fine_notice`, email only) inside the transaction that stamps `sent_at`. A refused email leaves the fine unsent; `ck_fine_sent_is_stamped` holds every later status to a send time.
- The member may contest strictly before `contest_deadline` (`sent_at` + 48h); at exactly 48 hours the window is closed, and from that moment the invoice is due.
- `invoice` sends `billing.fine_invoice` once, inside the transaction that stamps `invoiced_at`, under the row lock with the clock read after it. `send_fine_invoices` (hourly) sends the uncontested ones and any that failed; `decide` sends an upheld or reduced one itself. A member with no working account, or locked out of the portal (`lockout_reason`), is skipped and the page says so.
- Pay (`start_checkout`) holds the row lock across its Stripe calls and hands back the session still open for the same amount, so two windows share one payment. `mark_paid` is the one paid transition (webhook and return page). `paid_cents` is what Stripe took and never changes.
- From the moment a fine stands, invoiced or not, the same `deciders` may reduce or void it, which closes the open Checkout first. `_refund_excess` refunds what the change made due in the same transaction. `due_back_cents` is what the member is owed back now; a FAILED refund counts only for what is still owed of it (`failed_refunds`), so one settled another way is owed nothing. Retry on a fine asks Stripe what it already sent, under the lock, and sends only the rest (`refunds._fit_to_fine`). A payment landing late on a reduced or voided fine goes the same way.
- On Payments a fine's "..." menu has Retry Refund, one per refused refund still owed, and never Refund. On Reconciliation (`_fine_line`) its own split lines are the split: admin's part is Past Lives', labor and parts are the member's (`fine_payee`), paid like any producer's share. Never adjusted or omitted. Whoever was paid shows what they were paid, and Past Lives has the rest of what is collected: below zero when it covered more than it kept, and with the money waiting to be refunded in it. The note says both.
- Checkout takes cards only (`cards_only`). A session complete but unpaid is a payment on its way: Pay opens nothing new, and `checkout.session.async_payment_failed` forgets it.
- Nothing under $0.50 can be sent or reduced to while unpaid: Stripe can't charge it.
- An admin approves an incident (same member, guild and `incident_date`, voided and cancelled left out) over $200 in total, and any fine paying its writer for labor. Never the writer, the paid worker or the fined member (`approvers`); an approval names the version it saw, and an edit takes it back.
- `amount` stays on a voided or cancelled fine as its record, so anything that bills, sums or reports what is owed reads `Fine.objects.not_void()` or `Fine.owed_cents`.
- `submit` reads the people again (`_check_ready`): the member's account works, the source of authority still has standing, the payees are active. It also refuses a row saved since the caller read it. An approved fine whose notice failed may be sent again by its writer or an admin who could have approved it (`can_send`).
- Work instead of paying (`FineRecompense`, `hold`, `mark_work`): the source of authority (`judges`; the admins when that person is no longer an officer of the guild or an admin, has no working account or is the one fined) approves a repair or other work, for all of the fine (`covers` blank) or an amount, from the notice until it is paid, never while contested. A hold is an unmarked row, not a status. It blanks `invoiced_at` and closes the open Checkout for certain, or refuses, so nothing can be paid. Done takes `covers` off every split line, or settles the fine (`is_worked_off`, `owed_cents` 0); not good enough leaves it whole. What is left gets a new invoice, and the 30 days start again from it. A mark names the work it saw. A payment that still lands on a held fine pays it; on one worked off, all of it goes back; Billing Administrators hear of either.
- An unpaid invoice (`Fine.objects.unpaid()`) closes that guild's orientations and equipment to the member (`unpaid_fine_for`), at the late fee's gates: `OrientationSlot.ensure_bookable_for` (not for `by_staff`), `Equipment.booking_blockers` and `access_state`. A fine with no guild closes nothing. Only the fined member is told, with a link.
- `send_fine_invoices` also emails, once each, whoever marks the work when its due date has passed (`tell_overdue_work`) and, per invoice, the admins when a fine is unpaid 30 days after it (`flag_unpaid_fines`). Neither changes the fine; the register reads Unpaid over 30 days (`is_overdue`).
- Contested fines go to whoever holds the leadership listing title Guild Executor (`deciders`), else the admins; never the fined member.
- `can_view`: the fined member once sent, the guild's officers (`membership.permissions.fining_officers`), the source of authority, the Guild Executor, admins; a 404 to anyone else. The media bucket is public, so a photo's key is random and only `hub_fine_photo` serves it: never render `fine.photo.url`.
- The violation register (`fines.register`, `hub_violation_register`) lists every fine with a send time, narrowed to `six_months_ago` by its chips; a draft or one waiting for approval is not on it. `can_see_register`: an admin in effect or the Guild Executor, a 403 to anyone else.

## Payouts (`Payout`)

- Sources (exactly one): registration (one row per instructor, `payout_reg_payee_once`), orientation_booking, reservation (confirmed only, paid to `Equipment.payee`), cubby_payment, sale (one row per artist, `payout_sale_payee_once`), fine (one row per payee, their labor and parts together, `payout_fine_payee_once`).
- Fine (#1676): due 48h after it is paid. `ShareSource.for_fine` splits what the fine comes to as it stands, never what a waiting or refused refund still owes, and `decide` locks its rows before it asks Stripe for the refund, so no share goes out at the old amount. A share due before `BillingSettings.fine_payouts_since` (stamped by migration 0054) is owed by hand, since it may have been paid outside the portal. Once someone is paid, through Stripe or by hand, they keep it (Felix, 2026-12-29): a later reduction or void takes nothing back and asks nobody, and Past Lives covers it. So a fine's refund always carries `PL_COVERS` (`refunds._share_decision`), and `for_fine` answers with what was paid (`Payout.amount_cents`). What a payee reads (`fine_share_words` and the guild) never says fine, who was fined or why, and `Earning.payer` is blank.
- Tour credit (#1311, source `tour_credit`): its earner's fixed $50, due 48h after it is recorded. Never sent on its own since #1896 (a PENDING or FAILED row from before then has no `stripe_chosen_at` and keeps the old rules): `goes_through_stripe` is always False for it, so it is recorded OWED_MANUALLY (`AWAITING_CHOICE`, or `NOT_CONNECTED` for an earner who has not finished signup, which is what sends the invite) and waits in Owed now until an admin picks Paid by hand, Paid by credit or Send through Stripe. `send_credits_through_stripe` (payouts on and the account active now, `credit_can_be_sent`) turns the row PENDING under its lock (`Payout.choose_stripe`); the next `run_payouts` sends it. From then the row's status rules, and there is no undo. `stripe_chosen_at` dates that choice: the 3 day window (`stale`) and the snapshot test in `_retry_failed` count from it, not from `due_at` or `paid_on`. A FAILED one goes back to Owed now at the snapshot of the month it was chosen in, or 3 days after the choice while payouts are off. A credit Stripe gave up on can be chosen again: it is looked up in Stripe first, under a new attempt. The transfer names no charge, so it draws on the platform balance, and a short balance is a FAILED transfer like any other. Waiting puts it in the Billing Administrators' 8 AM digest (`billing.tour_credit_owed_admin`) every morning until it is settled or chosen; a give up or an Undo tells them again under a new period, and one a snapshot recorded early is told once it falls due. The digest links to `billing_reconciliation_tour_credit`, which finds the credit's month when opened (`credit_month`) and lands on the Credits tab. The earner's Payouts tab says Not paid yet, never a day. On Reconciliation its line holds the money in the earner's first producer row (`_TOUR_CREDIT_HOMES`), else their own Tour and Referral Credits row; the card (`tour_credit_rows`) only displays, and Paid by hand and Paid by credit on it post `tour_credit:<member>`; Send through Stripe posts the credits its confirm named. Credits count in no Collected, guild, Past Lives or Disbursed figure.
- A class's instructor share splits evenly (`split_evenly`, the first listed takes the odd cent). `class_payees` reads existing rows first, so editing the instructor list never moves a recorded share. A registration's rows are always made together (`payouts.record_together`, one transaction).
- `run_payouts` (job `send_payouts`, idle while `connect_enabled` is off) records each share 48h after the first session or slot starts (or after payment if later), and sends it with `source_transaction` and key `payout-<pk>-a<attempt>`. It first re-dates unsent PENDING rows (`refresh_unsent_due_dates`) so a moved class never pays early.
- Locks: the payment first, then its shares. Whatever refunds or changes a payment locks it with `select_for_update(no_key=True)` (`refunds._locked`, `fines._locked`, the webhook's `_lock_source`), never a plain one, which deadlocks with a send's COMMIT. `_send_one` takes the payment too (`_hold_source`) and leaves the share for the next run when somebody holds it, so a share is never sent while its amount is changing.
- A date edit the job missed (#993): before a never-tried row is sent, or any stale row is given up, it re-reads the share. A class moved later is looked up in Stripe first (a crash can roll back `attempted_at`), then re-dated (`Payout.hold_unsent`); a class with no session left is NOTHING_DUE, never owed by hand.
- Stripe is asked first (#1920): before a share is sent, retried, given up or recorded NOTHING_DUE, `Payout._ask_stripe` lists the transfers made for it (by their `payout_pk` metadata) under the row's lock, because a send cut off after Stripe accepted it rolls back every trace here. What it finds is recorded at Stripe's own amount and date, part by part, and flagged as a refund after a payout when less is owed now. If Stripe gives no answer or refuses, nothing is sent or written off. A key Stripe already used for another amount leaves the share for the next run, under a new attempt. `check_payout_transfers` compares every payout with Stripe and changes nothing.
- `goes_through_stripe` is the one rule (paid through Stripe, payee active before the payment, payouts on before it fell due). The job, the Payouts tab and Reconciliation all read it; `line_payouts` gives each line its `LineState`, so badges and columns always agree.
- States: Sent through Stripe, Owed now, Not yet due, Stripe retrying. A FAILED transfer is Stripe retrying (daily, one admin alert), never Owed now.
- Pay exactly once: once `Payout.is_settled` (sent, counted owed in a snapshot, or given up) its `due_at` never moves. `counted_owed_in` and `owed_since` pin which dates owe it. One marked paid stays in the window it was paid from: only a snapshot frozen before the payment moves it on (`_owed_at`, #1916), and a retake carries the first freeze time to the new snapshot, and the pin of each share the new one still counts.
- Owed now groups by when a share fell due (`due_earlier_lines`); revenue columns group by payment date.
- A share paid by hand whose date is corrected into dates a snapshot already froze is owed from the first day after them (`owed_from`, `owed_after_snapshot`, #993); the next snapshot pins it, so it counts once.
- `ReconciliationSnapshot.take` refuses dates not yet over (`SnapshotTooEarlyError`), freezes the ledger first, then reads.
- Paid by hand: `mark_paid_by_hand` refuses all unless every share is `LineState.OWED`; it sets `paid_by_hand_at` / `paid_by_hand_by` on a row that stays OWED_MANUALLY, and `amount_cents` to what Owed now asked at that moment (#1897), so the row says what was handed over. Every confirm posts the amount it named (`cents`), and a share or a total that changed since, or a post with no amount, is refused with a toast (`ShareChangedError`); Mark all paid is refused too if the shares in Owed now changed. Undo clears both fields.
- Gift credit: a class paid with credit pays payees the full share when every credit part names a certificate (credit with no certificate owes the share by hand). `Payout.transfer_parts` splits it; credit parts are sent from the certificate's charge with key `payout-<pk>-g<certificate>-a<attempt>`, and `GiftCertificate.transfer_room_cents` (under its row lock) never lets a certificate's transfers pass its amount (`CertificateOverdrawnError`). A share part of which landed is never owed by hand.
- Two card charges (#1702): a class signup that also paid a balance through a Payment Link (`balance_payment_id`) splits its card part by what each charge still holds (`card_charges_left`), the balance charge first; that part names its own charge, key `payout-<pk>-b-a<attempt>`, `payment_intent` metadata, reversal key suffix `-b`. Reconciliation adds both charges' fee records; the fee job's find pass lists `balance_payment_id` too.
- Refund of a paid share, a fine's aside: both refund forms require a choice (`RefundShareDecisionForm`). `settle_refund_share` reverses this refund's portion of each sent share (key `payout-reversal-<refund pk>-<payout pk>`, looked up first since keys expire), one `ShareReversal` each, so a retry reverses only the rest. A refusal falls back to Past Lives covering it, one alert.

## Splits

| Source | Split |
|--------|-------|
| Product (tab) | `ProductRevenueSplit` rows |
| Reservation | `BillingSettings.reservation_*_percent` (manager / guild / Past Lives) |
| Cubby | `cubby_guild_percent` / `cubby_pl_percent` (must sum to 100); no frozen payee keeps it all with Past Lives |
| Piece sale | `piece_artist_percent` / `piece_pl_percent`, frozen as `sell.Sale.past_lives_percent`. The one split net of a fixed card fee (2.9% plus 30 cents); every other source splits the gross. A refund comes off what it splits (`Sale.split(refunded_cents)`, #1744); a full one returns the piece to Draft |

## Credit and gift certificates

- `Credit` constraints: `ck_credit_nonzero`, `ck_credit_unit_item` (dollar lines have no item, hours lines one), `ck_credit_one_owner` (a member or a certificate's code). Hours credit: `membership/AGENTS.md`.
- Spending draws oldest certificate first, credit with no certificate last (`CreditQuerySet.member_sources`); a RESTORED line keeps its certificate. Class checkout: `classes/AGENTS.md`, Paying with credit.
- Refunds: `issue_refund` gives the credit part back (`give_back`, under the source row lock) and sends only `card_cents` to Stripe. `Registration.amount_refunded_cents` counts every row's credit part; Retry sends the card part only.
- `gift_certificates.mark_issued` (under the row lock) makes the unique code and its BOUGHT line once, then enqueues `send_gift_certificate_emails`. `redeem` moves the balance to a member once; failed codes are rate limited.
- Buy pages: `hub_gift_certificate` (members) and `gift_certificates` (public), Checkout `kind=gift_certificate`. `gift_certificates_enabled` off 404s both; a paid Checkout is issued regardless. The public page's Pay is rate limited per address (`gift_certificate_buy`, 10 an hour, 30 a day).
- A certificate's payment going back (`charge.dispute.created`, or `charge.refunded` through `_dispatch_charge_refunded`) runs `gift_certificates.reverse_payment`: `GiftCertificate.freeze` writes negative FROZEN lines on the code, then each redeemer, for what they still hold (a partial refund only up to the refunded total), and a dispute or full refund stamps `frozen_at`. `CreditQuerySet.spendable()` drops every line naming a frozen certificate from `dollar_balance`, `member_sources` and `code_balance`, so credit a later refund gives back stays unspendable. A partial refund records its total on `reversed_cents`, and `CreditQuerySet.refund_hidden` keeps whatever it could not freeze off those reads when spent credit comes back. The Billing Administrators get the forced `billing.gift_certificate_reversed` email (what was frozen, what was spent). On the Gift Credit card FROZEN counts against sold.
- Gift Up certificates (#1931) are imported once by `import_gift_up_certificates <csv>` (a dry run without `--write`; one refused row stops the write; its `COLUMNS` await the real export). `GiftCertificate.add_imported` writes an IMPORTED line, never BOUGHT, dated the day it runs, with no email, Discord post or activity. The code is stored as `normalize_code` reads it, so the unique constraint refuses two that read alike. No Stripe charge is behind one: `paid_parts` counts its credit as credit with no certificate (the whole share is owed by hand), `_certificate_fee_cents` skips it, and Payments leaves it out of Collected. The Gift Credit card gives imports their own line.
- On Payments a certificate reads Unredeemed while its code holds money and Redeemed once it holds none (`PaymentRow.redeemed`, `CreditQuerySet.code_balances`); what an unpaid checkout holds is not spent, by the card's own `_spent_q` (`unpaid_holds`, `code_holdings`), nor on the certificate's own page; one whose payment went back is neither. The Gift Up source narrows the certificate rows; it is no kind of its own.
- Resend Email (#1932): in the menu of a certificate whose code holds money, for whoever passes `billing_admin_access_required`. `gift_certificates.resend` locks the row, refuses one used up or frozen, saves the address and makes a `GiftCertificateResend` (the same address twice from one opened modal, its `press`, is one); the recipient's email goes out by task after the commit, which writes the resend's `outcome` (sent, refused, nothing left, or address corrected by a newer resend while it waited) for the certificate's page, with what the code still holds (an unpaid checkout's hold counted), never the receipt. The code is in no modal, page, activity row or log line.
- Gift credit is never in a revenue, guild or Past Lives column: the Gift Credit card on the Credits tab (holders of Financials) rolls the owed total forward.
- My Tab (`hub.views.tab_detail`) shows credit to every member, whatever the my_tab switch says.

## The Payments Dashboard's tabs (#1897)

`_DashboardTabs` (`billing/views.py`) decides the row: Payments; Transactions (every reconciliation line, the ones paid earlier that fell due included); Reconciliation (Reports for a scoped viewer: tiles, payouts needing attention, a table per kind of recipient); Credits (tour and referral credits, gift credit); Snapshots (holders of Financials). Transactions and Reconciliation follow the Reports scope, Credits `PaymentsScope.shows_credits`; a refused tab, its partial and its CSV answer 403. Each tab is one pane that re-fetches its own partial on `reconciliation-changed` (Payments on `refund-done`), with its dates, filters and page.

- A Transactions or Credits number opens exactly the rows it counts: `counted_on` is the one rule, shared by the count (`TransactionLine.counts_for`, `tour_credit_rows`) and the filter. A scoped viewer's guild row counts their purchases, not tab charges, for the same reason. Never write a second test for "counts".
- With a Payout filter the rows are every share in that state in these dates, whenever paid, so their total is that column's.
- Past Lives keeps is `AuditReport.past_lives_keeps_cents`: its part less Stripe's fees, a piece sale's fee not taken twice, less what payees kept above their shares (`paid_over_lines`, read only when asked), and less what it holds of a fine until its refund goes through (`held_cents`). It is the sum of what those payments' own pages say, but for one case: seats of one card charge confirmed in different windows, since a window splits the charge's fee among the seats it lists and a page among all of them. No other total, snapshot or CSV takes the kept or held money off.
- How someone else is paid is the treasurer's to read. `scope_reconciliation` takes other people's payout states and the notes off a scoped viewer's lines and lists a line paid earlier only for its own payee, and `build_transactions` drops their Payout filter: a row that came and went with it would tell them.
- Take Snapshot takes a month that is over or any From and To (`TakeSnapshotForm`); `ReconciliationSnapshot.take` refuses dates not over yet, and the refusal comes back in the modal.
- Every text cell of the three CSVs goes through `core.csv_cells.neutralise_formula`; figures do not.
- Search asks only what a row shows its viewer (`LedgerSearch`): a hidden amount (#1892) is taken off before it.

## A page per transaction (#1897)

`billing_transaction` is `/billing/admin/transactions/<kind>/<pk>/`, with `pane/` (the refresh) and `print/`. A kind is a Payments source, `tour_credit`, or `purchase` (a `TabEntry`: what a tab payment is to a scoped viewer; a holder is redirected to its charge). `PaymentRow.detail_url` and `TransactionRow.detail_url` name it.

- Both readings of money come from the month's own builders asked for one row: `payment_row` (Payments) and `transaction_line` (Reconciliation). `rows_picked` is the only fork: a window, or a `Q`. Never work a share, a fee or a state out in the page; add what it needs to the line (`percents`, `PieceFee`).
- `transaction_line` builds a class signup beside the other seats of its card charge, since they split one Stripe fee.
- `Sight` settles who sees what before anything is put in words: everything (Financials), theirs (`PaymentsScope.own_line` takes other people's shares and Stripe's figures off the line), or no amounts (#1892). Missing and out of scope are the same 404.
- A fine's page (#1676) tells what came before its payment, and why it changed, only to someone who may open the fine (`PaymentRow.item_url`). Someone already paid shows what they were paid, "Already paid and kept", and `TransactionLine.covered` is how much of it Past Lives covered. That is in their share and out of Past Lives', so `paid_over` is nothing for a fine. Every refund of a fine carries `PL_COVERS`, so the refund itself never says a share was kept.
- What Happened holds only dates the database has. What it knows happened with no date (a second card charge, a cubby refund) reads No date. What it says of the day comes from the source's status (`_class_events`, `_orientation_event`, `_reservation_events`): nothing records that an orientation was held.
- `TransactionLine.paid_out` is what each payee was really paid and still holds (`payouts.paid_out`), and `paid_over` what is above their share, which the page takes off Past Lives keeps. `transaction_line` fills it, and `ReconciliationResult.paid_over_lines` for the month's Past Lives keeps.
- The Actions menu is the row menus themselves (`_transaction_menu.html`, `_payment_menu.html` with `on_page`), so an item is added there, once.

## A statement per guild and person (#1897)

`billing_statement` is `/billing/admin/statements/<recipient>/` (`recipient_param`: `instructor:12`, `pl`), with `pane/` and `print/`, for the dates in the query. It explains one Reconciliation row.

- It works nothing out. The rows are `build_transactions`' own, each payout state's are the ones its Payout filter lists, the fees are the audit report's, and the totals are the row's. `tests/billing/statement_page_spec.py` adds every row of a month up again.
- `PAYOUTS` holds every share of a counted line exactly once, so the states add up to Amount plus the shares from before these dates that fell due in them, which come off on a line of their own. A new `LineState` must land in one of them.
- A member's tour and referral credits are held in their first producer row, so `tour_credit:<member>` opens that row's statement (`ReconciliationResult.holding`).
- `PaymentsScope.opens_statement` is the one gate: anyone's for a holder of Financials, else their guilds' and their own, 404 otherwise, before any money is read. `RecipientAllocation.statement_url` and the other links are blank for one that would not open.
- A guild's share has no payout state: nothing sends it and nothing records it paid.
- A fine (#1676) is a source like a tab: its shares are sums of its own lines (`_OWN_SPLITS`). `TransactionLine.covered` is already in its payee's share and out of Past Lives', so it is said beside both and never taken off again. A guild's statement leaves out the fines its viewer may not open, as their Reports row does, and never says so.
- Someone's own statement is their Reports row, which can leave out money they are owed (every piece sale; orientations, reservations and rent of a guild they do not lead or staff, and the ones of no guild; a class they no longer teach). `not_on_reports` says so and names where the rest is, never whether there is any.
- A fee nobody has read says why through `stripe_fees.unread_fee`, on every page and count: still to be read, or never. A snapshot froze no reason, so its print says not read yet of them all, but for one taken before #986, which froze no transactions and reads them live.
- Its Actions and its rows' are the tabs' own menus (`_recipient_menu.html`, `_reconciliation_tour_credit_menu.html`, `_transaction_menu.html`) and confirms.

## Who sees Payments and Reports

`PaymentsScope.restrict(kind, queryset)` is the one filter, server side, never by hiding columns:

- **Holders of Financials** (`membership.financials.is_holder`, #1892): every payment and amount on Payments and Reports, the Reconciliation actions (`hub.view_as.financials_required`) and the monthly money report (`report_recipients`). The Admin role does not include it.
- With no holder the month stays unclaimed and `send_money_report` fails, alerting the Webmasters; `take_reconciliation_snapshot` (every 15 minutes) enqueues it again for the just ended month, so it goes out once someone holds Financials.
- **Admins and Billing Administrators without it**: every row on Payments, Overview and Open Tabs, amounts and totals Hidden. `PaymentsScope.hides_amounts` says so and `build_payments_ledger` takes the money off the rows (`PaymentRow.with_amounts_hidden`), so the page, the refresh and the CSV never hold it. Rows of a guild they run or a class they teach keep theirs (`own_pks`; a tab charge only when every purchase on it is their guilds'). Reports is their own share (`PaymentsScope.for_request(request, reports=True)`), and opens for an admin even when empty.
- **Django admin**: every model of this app but `BillingSettings` and `Product`, plus `CubbyPayment`, `Sale` and `SaleArtist`, opens for holders only; `plfog.auto_admin.needs_financials` is the one rule, so a new billing model is covered by default.
- **Guild leads and staff** (`manageable_guilds`): their guilds' registrations, orientations, reservations, late fees, cubby invoices and My Tab purchases (one row per purchase, never the tab charge).
- **Fines** (#1676): only for guilds the viewer may fine for (`PaymentsScope.fine_guild_ids`), so an Orientor or custom title sees none on any tab, count, search or export, and the fine's money comes off their guild's Reports row too (`billing.scope._without`). One with no guild is an admin's alone. A payee sees their share on their Payouts tab, never the fine; on Reports it counts only on a fine they may open (`fine_payee` in `recipient_keys`).
- **Instructors**: every registration of classes they teach, with their own part of the share.
- **Piece sales and gift certificates**: nobody's guild or class, so amounts are for holders only.

A scoped viewer gets no refund, snapshot, adjust or mark paid control. `hub.view_as.payments_access_required` and `reports_access_required` gate reads; every money changing endpoint keeps its own stricter decorator, so a scoped viewer's POST answers 403. There is no guild filter, so a crafted `?guild=` changes nothing.

## Stripe accounts

- **Platform**: credentials on `BillingSettings`, encrypted with `STRIPE_FIELD_ENCRYPTION_KEY` (Fernet). Losing it bricks them.
- **Previous account**: `BillingSettings.previous_*`. `_on_owning_account` retries a refund, refund list or Checkout Session read on it once on `resource_missing`; creation calls never fall back. `switch_to_new_account` (Stripe tab, `NewStripeAccountForm`) moves the current credentials to Previous in one transaction; a normal save never moves credentials.
- **Guild accounts** (`StripeAccount`): one linked row per guild (`uq_stripeaccount_linked_guild`); `objects` is linked only, `all_objects` includes removed. Live mode only. `link()` refuses a non `sk_live_` key or a second account and verifies with Stripe; `remove()` is refused while `has_live_rentals`, blanks secrets, keeps the row (rentals keep their FK) and resets `cubby_charge_account`. Admin only, from the Pricing tab. Cubby helpers take `account` (`None` is the platform). `verify_webhook_event` returns the signing account; a guild account's event goes only to `_GUILD_ACCOUNT_HANDLERS` and never to `stripe_fees.note_event`. A guild account's payment is the guild's money: Reconciliation and fees read `CubbyPayment.objects.on_past_lives_account()` only, and `record_invoice_paid` freezes no payee for it.

## Stripe fees

Webhooks only add or refresh a pending `StripeFeeRecord` (no Stripe call, so an outage never blocks a payment). `sync_stripe_fees` reads pending rows (a test mode run never reads live rows). Only a recorded row counts; pending reads as unknown, never zero. A read that started at or before `refresh_requested_at` writes nothing. `StripeFeeRefund` rows are never deleted.

## Entry points

URLs: `billing/urls.py` (prefix `/billing/`). Key names: `billing_stripe_webhook`, `billing_eventbrite_webhook`, `billing_admin_dashboard` (Payments, Reports, Settings), `billing_payouts_start`.

Scheduled jobs (`core/scheduled_jobs.py`): `bill_tabs`, `send_payouts`, `sync_stripe_fees` (`--backfill`), `send_orientation_bill_reminders`, `send_fine_invoices`, `take_reconciliation_snapshot`, `sweep_stale_refunds`. By hand: `check_payout_transfers` (read only), `retake_reconciliation_snapshot --month YYYY-MM`, `import_gift_up_certificates <csv> [--write]` (#1931), `backfill_tour_credits [--dry-run]` (members whose Join Date is 2026-11-17 or later, or blank; a blank row on file before then is skipped and printed; only tours started by the time they joined count; safe to rerun, tells each earner).

## Specs

`tests/billing/` (factories in `tests/billing/factories.py`) and `billing/spec/`.
