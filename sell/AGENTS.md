# sell: Sell Your Work (#1484)

Members sell pieces they made from a shelf at Past Lives; a Shopper scans a piece's QR code and buys
it. The issue (#1484) is the full design; it ships in seven parts. Words: **Piece** and **Shopper**
(`CONTEXT.md`).

## Part 1 (this code): the listing, no money

- **Switch:** `BillingSettings.piece_sales_enabled`, off by default, on the Billing Settings tab of the
  billing dashboard. Not a Manage Features switch: those start on and gate nothing here.
  `BillingSettings.piece_sales_on()` reads it in one query and never creates the row.
- **Access:** `hub.view_as.piece_sales_access_required` / `has_piece_sales_access`: while the switch is on,
  an admin by the actual role, or an active member holding the **Sell Your Work** permission
  (`AdminCapability.Capability.SELL_YOUR_WORK`, granted on the member edit page's Permissions tab, #1557).
  With the switch off nobody gets in, admins included. Anyone else, an account with no member record
  included, gets a 403. Revoking the permission leaves their pieces up and buyable.
- **Co-artists:** `PieceForm` offers active holders, admins and anyone already an artist on the piece
  (so an edit still saves after a co-artist is revoked); a posted pk outside that list fails validation.
- **Sidebar:** the Sell Your Work entry (`hub.context_processors._sell_nav`, lazy, and
  `hub/partials/_sidebar_sell_link.html`) follows the same rule, so it is gone for everyone while the
  switch is off. Search lists `sell.your-work` through the `piece-sales` gate in `core.search.GATES`.
- **Models:** `Piece` (`uuid` is the permanent random id for the future `/p/<uuid>/`; price at least $1 by
  validator and `CheckConstraint`; `quantity`; `is_hidden`), `PieceArtist` (one row per artist, the creator's
  first, with `share_percent`: a whole percent of the artists' portion of a sale, 1 to 100 by check
  constraint, one row per member per piece; a piece's rows total 100 by `Piece.check_shares`, run from the
  form and `Piece.clean`) and `PiecePhoto` (`sort_order` 0 is the cover; HEIC and large photos are
  normalized on save). `Piece.status` is read, not stored: Hidden, else Sold at quantity 0, else Listed.
  What Past Lives takes from a sale is part 6's (below): one site-wide pair, no guild or shelf cut.
- **Shares:** `Piece.set_artists(co_artists, shares)` writes the rows. With no shares an unchanged set keeps
  its shares and a changed one splits evenly (`Piece.even_split`, remainder to the creator). New Piece and
  Edit draw one percent input per artist with a live total (Alpine, `share_<member pk>`).
- **Pages** (`views.py`, `/sell/`): the list; New Piece (photos through `components/gallery_manager.html`'s
  create mode, so a photo can be removed before Save); Edit (every field but the photos); Hide (behind a
  confirm), Relist and Delete (behind a confirm; photos go with it). A piece is looked up through `Piece.objects.for_artist`, so anyone else gets a 404.
- **Admin:** `PieceAdmin` with a Hide action. An artist may relist a piece an admin hid (part 1 only).

## Part 2: Print Label

- **Address:** `Piece.public_url` is `/p/<uuid>/` on the public host (`core.urls_util.book_absolute_url`,
  as a class's QR). Built as a string; the page is part 3's. Never change it: labels are printed.
- **Page** (`piece_label`, `/sell/<pk>/label/`, from the "..." menu and Edit's header): the 3.5 by 2 inch
  tag (QR, title, price, every artist by `public_name`, the wrong-piece line with Site Settings' Support
  email, dropped when blank), Print and the PNG and SVG downloads (`piece_qr_download`,
  `/sell/<pk>/qr.<svg|png>/`, registered in `tests/download_links_lint_spec.py`). The tag is paper, light in
  both themes; `sell.css` `@media print` prints it alone.
- **Access:** the Sell Your Work gate, then `Piece.objects.labels_for`: the piece's artists, or an admin (the
  actual role) on any piece. Anyone else gets a 404. A label is read only, so this is the one admin path.

## Part 3: the public piece page

- **`/p/<uuid>/`** (`public_views.piece_page`, `sell.public_urls`), on the classes host for anyone, no
  account. `/p/` is in `PUBLIC_ONLY_PATH_PREFIXES`, so the members host 302s there with the same path and
  query, and in `LOCKED_OUT_BOOK_PATH_PREFIXES`, so a guest account signed in on the classes host still
  opens it. A printed label carries this address for years: never change it.
- **What it shows:** the photos (the shared photo viewer), title, price, description; "Is this the piece in
  front of you?" with **No, this isn't it** and "All sales are final."; the support panel naming every
  artist by `public_name` with their profile photo when set, and the thank-you line. Nothing else about an
  artist. **Yes, buy it** (part 4) shows only while `Piece.open_for_checkout()`. Quantity 0 shows **Sold**
  in place of the question.
- **Wrong-piece help** (`sell/public/wrong_piece.html`, the Support email from Site Settings): **No, this
  isn't it** (`?wrong=1`, 200), a hidden piece and an address no piece has (404) read the same, so a hidden
  piece gives nothing away. `Piece.objects.on_public_page(token)` decides, and takes a malformed id too.
- `noindex`, and no sitemap lists it.

## Part 4: Sale, and Checkout as a card hold

- **Yes, buy it** posts to `public_views.buy` (`/p/<uuid>/buy/`). It opens Checkout only while
  `Piece.open_for_checkout()` (the switch on, not hidden, a copy left), the same rule that shows the button;
  otherwise no session is made: hidden or unknown gets the wrong-piece help (404), switch off or sold out goes
  back to the piece's page.
- **Checkout** (`sales.start_checkout`): `billing.stripe_utils.create_checkout_session` with `hold_only`,
  `kind=piece_sale`, `piece_id`, the piece's price and no `customer_email` (Stripe's page asks for it; the
  argument is optional, and every other caller still passes one). A random idempotency key per press. Back
  to `/p/<uuid>/bought/?session_id={CHECKOUT_SESSION_ID}`, or the piece's page on cancel.
- **Settling** (`sales.settle`, the one money in hand transition): the webhook (`webhook_handlers`, last in
  billing's Checkout fan-in) and the return page (`public_views.bought`, through `sales.settle_landed`) both
  call it, under the piece's `select_for_update`, Stripe called inside the lock as confirming an orientation
  hold does. A sale already on the PaymentIntent changes nothing. A hold with a copy left is captured and
  recorded as one `Sale`, one fewer left; with none left (or no piece) it is released, never charged then
  refunded. A failed capture or release is read back; Stripe unreachable raises `SettleUnavailable`, so the
  webhook answers 500 and Stripe retries, and the return page says it is still confirming. A PaymentIntent
  already charged with no sale (a lost commit) is recorded, never refunded.
- **"A copy left" is `quantity > 0`** only: a piece hidden while a Shopper paid still sells to the Shopper
  holding it, so "This piece just sold. Your card was not charged." is only said when true.
- **Return page** (`sell/public/bought.html`): thank you ("You bought <title> from <artists>. You can take it
  with you. All sales are final."), just sold, or still confirming with Check again.
- **Models:** `Sale` (piece PROTECT, `price` as charged, `stripe_payment_intent_id` unique,
  `stripe_session_id`, `sold_at`) exists only for money taken. `SaleArtist` copies each `PieceArtist`
  share when it sells. **Part 6 splits the artists' money by these frozen `SaleArtist` shares**, which may be
  uneven (the issue text says even; part 1 made shares a whole percent per artist). The Past Lives percent,
  the net of fee split and the `Payout` source are part 6's and notices part 5's (below); Payments part 7's.
- **Delete** refuses a piece with a sale ("Hide it instead").

## Part 5: Piece sold notices

- **When:** `Sale.record` enqueues `sell.notices.notify_sold` (the durable task queue, `core/tasks.py`) once the
  sale commits. A released hold records no sale, so the Shopper who missed the last copy produces no notice; a
  rolled back sale enqueues nothing. Every emit's period is `sale:<pk>:sold`, so the task is safe to run twice.
- **Who:** each `SaleArtist` gets `sell.piece_sold` (bell, email and push, each on by default and switchable;
  category Sell Your Work, push channel General) with `templates/sell/emails/piece_sold.{txt,html}` in the
  notification shell. An artist with no account gets nothing. The Billing Administrators get
  `sell.piece_sold_admin` on the bell only, linking the piece's page.
- **Estimates** (`sell.sales`): `estimated_fee_cents` is Stripe's standard card rate (2.9% plus 30 cents);
  `estimated_share_cents` is the price less that fee, less `past_lives_percent()`, times the artist's frozen
  `SaleArtist` share, to the cent. `past_lives_percent()` is the Billing Settings value (part 6); nothing
  else hard codes the percent. The pay date is the sale plus `billing.payouts.PAYOUT_DELAY`,
  "about" that day when payouts are on and the artist's payouts account is active, otherwise "by hand at the
  end of" that month. The notice marks both as estimates.

## Part 6: the money split and artist payouts

- **The pair:** `BillingSettings.piece_artist_percent` / `piece_pl_percent` (whole percents, 80 / 20, summing to 100), the Piece
  Sale Splits on the Billing Settings tab's Reconciliation Splits card (`ReconciliationSettingsForm`).
  `Sale.record` freezes the Past Lives percent on `Sale.past_lives_percent`, so a later change moves no sale
  already made. `sales.past_lives_percent()` is the Billing Settings value, the one the next sale freezes (part 5's
  estimates read it); a sale's own split reads its frozen `past_lives_percent`.
- **Fee first** (`Sale.split(fee_cents)`, `split_net`): the net is the price less the fee Stripe actually charged
  (the sale's `StripeFeeRecord.fee_cents`). Past Lives takes its percent of the net, rounded half up; the artists
  split the rest by the frozen `SaleArtist` shares, every artist but the first rounded down and the first listed
  taking what is left, so the lines always sum to the net. A refund made in Stripe changes nothing here (all sales
  are final; the fee read once stays).
- **Pending until the fee is read:** `Sale.objects.fee_recorded()` / `fee_pending()`. Piece sales are in
  `stripe_fees.paid_sources()` (`"piece"`), so the daily fee sync reads them. A pending sale is no
  `billing.payouts.Earning`: nothing is recorded, sent or frozen by a snapshot for it, and Reconciliation's
  `line_payouts` gives each artist share `LineState.FEE_PENDING`, which counts in Not yet due.
- **Payouts:** each artist's part is a `billing.Payout` with `sale` set (one row per artist, `payout_sale_payee_once`),
  through the same `run_payouts` as every other share: due 48 hours after payment (never moves), recorded and sent
  only once the fee is read, so a due share waiting on its fee goes on the first run after. An artist without
  payouts set up is Owed at month end and gets the Set up payouts invite. Any sale's artists get the Payouts tab
  (`has_earning`); the share shows on it once the fee is read.
- **7 day alert:** `payouts.alert_fee_waits` (every payouts run, payouts on or off) stamps
  `Sale.fee_wait_alerted_at` and queues `billing.notifications.alert_piece_fee_waiting` (durable queue,
  `automation.failed` to the Webmasters) once per sale still waiting a week after payment.
- Payments, Reconciliation and the artist's own view are part 7's (below). `line_payouts`, `mark_paid_by_hand`
  and `undo_paid_by_hand` take source kind `"piece"` (`Payout.sale`), and a failed piece transfer reads "<title>
  sale" under Payouts Needing Attention.

## Part 7: Payments, Reconciliation, the artist's sales and the take-home

- **Reconciliation** (`billing.reconciliation._piece_line`): one Piece line per sale, payer "Shopper". Gross is the
  price, Net the split net (price less Stripe's fee), and the shares are Past Lives' frozen percent and each
  artist's part (`Sale.split`) under the Artists producer group (`RecipientKind.ARTIST`), so they sum to Net and
  to the grand total. The note spells the split out. Until the fee is read the split is pending: the shares use
  the fee estimated at the standard card rate, the note says so, and each artist share is `FEE_PENDING` (Not yet
  due). Earlier sales falling due in the dates join Paid Earlier. Mark paid and Undo take `piece`; a piece line
  has no Adjust or omit.
- **Payments** (`payments_panel._piece_rows`): one Piece sale row per sale, Paid, no refund action, "All sales are
  final" in its action cell, the item linking the public page; the Piece sales chip shows to unscoped viewers.
- **Who sees it** (`PaymentsScope.restrict("piece")`): admins and Billing Administrators. A Billing Administrator
  sees every sale and the Artists rows on Reports too (`PaymentsScope.piece_sales`), which opens Reports to one
  who runs nothing once any piece has sold. Guild leads, staff and instructors see none.
- **Sell Your Work** lists each sale under its piece (`billing.payouts.artist_sales`): date, price, the viewer's
  share and its payout status, the Payouts tab's own words; "Waiting on Stripe's fee" with an estimate before.
- **Take-home** on New Piece and Edit (`PieceForm.estimate`, live under Price): the price less Stripe's card fee
  at the standard rate, less the Billing Settings Past Lives percent, times the viewer's share.
- **Set up payouts invite** reads "after a piece sells" for a sale's share (`notifications._invite_timing`).

## Traps

- **Photos are fixed once listed.** Edit never reads uploads (the form is not multipart and the view
  passes no files), so a crafted POST cannot add, remove or reorder photos. To change them, hide the
  piece and list a new one.
- **Delete is refused once a piece has sold** (part 4): its sales are the record of money taken, and
  `Sale.piece` is PROTECT. A piece with no sale deletes as before.
- **Only the creator changes the artists and the shares.** For anyone else `PieceForm` drops the
  Co-artists field, shows the shares read only, and refuses a post that changes either, so no co-artist
  can raise their own share or take the creator off. Their other edits still save.
