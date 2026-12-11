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
- **Models:** `Piece` (`uuid` is the permanent random id for the future `/p/<uuid>/`; `price` is the shelf
  price, at least $1 by validator and `CheckConstraint`, set from the artist's price (#1586, below); `quantity`; `is_hidden`), `PieceArtist` (one row per artist, the creator's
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
- **The share** (`notices.share_of`): the artist's part of `Sale.split()`, the same number the payout sends,
  shown as "Your share: $X". The pay date is the sale plus `billing.payouts.PAYOUT_DELAY`, that day when
  payouts are on and the artist's payouts account is active, otherwise "by hand at the end of" that month.
  No Sell Your Work copy says "about", "at least", "estimate" or "~" (#1586, Felix 2026-12-10).

## Part 6: the money split and artist payouts

- **The pair:** `BillingSettings.piece_artist_percent` / `piece_pl_percent` (whole percents, 80 / 20, summing to 100), the Piece
  Sale Splits on the Billing Settings tab's Reconciliation Splits card (`ReconciliationSettingsForm`).
  `Sale.record` freezes the Past Lives percent on `Sale.past_lives_percent`, so a later change moves no sale
  already made. `sales.past_lives_percent()` is the Billing Settings value, the one the next sale freezes (New
  Piece's line reads it); a sale's own split reads its frozen `past_lives_percent`.
- **The fixed card fee** (#1586, `sales.card_fee_cents`): every sale is split as if Stripe took exactly 2.9%
  (rounded half up) plus 30 cents. `Sale.split()` takes that fee from the price, Past Lives its frozen percent
  of the rest, rounded half up, and the artists split what is left by the frozen `SaleArtist` shares, every
  artist but the first rounded down and the first listed taking the odd cents. When Stripe charges more (a
  foreign card), Past Lives' cut covers it; the artists never see a different number.
- **Shelf price** (`sales.shelf_price_cents`, `Piece.set_artist_price`): the artist enters their price before
  the card fee (`PieceForm.price`, not a model field); the shelf price is the lowest price that leaves exactly
  that once the fee is taken, so `Sale.split()` starts from the artist's price to the cent. Edit shows
  `Piece.artist_price_cents` and moves the shelf price only when that number changes, so a piece listed before
  #1586 keeps its printed label; the $1 minimum is on the artist's price and checked only when it changes.
- **No fee wait:** a sale is a `billing.payouts.Earning` from the moment it sells. `Sale.fee_wait_alerted_at`
  and `billing.notifications.alert_piece_fee_waiting` (a no-op) stay one release for the deploy, then go.
- **Payouts:** each artist's part is a `billing.Payout` with `sale` set (one row per artist, `payout_sale_payee_once`),
  through the same `run_payouts` as every other share: due 48 hours after payment (never moves). An artist without
  payouts set up is Owed at month end and gets the Set up payouts invite. Any sale's artists get the Payouts tab
  (`has_earning`).
- Payments, Reconciliation and the artist's own view are part 7's (below). `line_payouts`, `mark_paid_by_hand`
  and `undo_paid_by_hand` take source kind `"piece"` (`Payout.sale`), and a failed piece transfer reads "<title>
  sale" under Payouts Needing Attention.

## Part 7: Payments, Reconciliation, the artist's sales and the take-home

- **Reconciliation** (`billing.reconciliation._piece_line`): one Piece line per sale, payer "Shopper". Gross is the
  price, Net the price less the fee Stripe charged once the fee sync reads it (the fixed fee until then), each
  artist's part is `Sale.split`'s under the Artists producer group (`RecipientKind.ARTIST`), and Past Lives gets
  Net less the artists' parts, so the lines sum to Net and Past Lives covers any fee above the fixed one. The note
  spells it out, with what Past Lives covered when Stripe charged a different fee. Earlier sales falling due in the dates join Paid Earlier. Mark paid and Undo take `piece`; a piece line
  has no Adjust or omit.
- **Payments** (`payments_panel._piece_rows`): one Piece sale row per sale, Paid, no refund action, "All sales are
  final" in its action cell, the item linking the public page; the Piece sales chip shows to unscoped viewers.
- **Who sees it** (`PaymentsScope.restrict("piece")`): admins and Billing Administrators. A Billing Administrator
  sees every sale and the Artists rows on Reports too (`PaymentsScope.piece_sales`), which opens Reports to one
  who runs nothing once any piece has sold. Guild leads, staff and instructors see none.
- **Sell Your Work** lists each sale under its piece (`billing.payouts.artist_sales`): date, price, the viewer's
  exact share and its payout status, the Payouts tab's own words.
- **Take-home** on New Piece and Edit (`PieceForm.take_home`, live under Price): the shelf price shoppers pay and
  the viewer's exact share, worked out in the page with the same whole cent rules as `sales.shelf_price_cents`
  and `split_net` (the creator takes the odd cents) at the Billing Settings Past Lives percent.
- **Set up payouts invite** reads "after a piece sells" for a sale's share (`notifications._invite_timing`).

## Shop pages (#1609)

- **Addresses:** `/shop/<artist>/` (`public_views.artist_shop`) and `/shop/` (`past_lives_shop`), in
  `sell.shop_urls`, on the classes host for anyone. `/shop/` sits beside `/p/` in `PUBLIC_ONLY_PATH_PREFIXES`
  and `LOCKED_OUT_BOOK_PATH_PREFIXES`. Both are a 404 while the Piece sales switch is off, `noindex`, in no
  sitemap and in no top menu during the beta. Each card opens the piece's `/p/<uuid>/`.
- **The artist's address** is `Member.artist_slug` (unique when set), minted by `Member.ensure_artist_slug`
  from `PieceArtist.save`, so every artist on a piece has one; migration `membership 0317` gave every artist
  before it one. **The setting** is `Member.shop_visibility`: Listed (own page and `/shop/`), Unlisted (own page
  only), Off (no page), Listed by default, saved from Sell Your Work (`views.shop_setting`, `ShopForm`), where
  Share My Shop (`components/share_menu.html`) shows unless Off.
- **What shows:** `Piece.objects.for_sale()` (not hidden, a copy left). An artist's page shows every piece they
  are an artist on (`in_shop_of`); `/shop/` shows a piece while any of its artists is Listed
  (`in_past_lives_shop`). The member directory's Shop link reads `MemberQuerySet.with_open_shop`.

## Traps

- **Photos are fixed once listed.** Edit never reads uploads (the form is not multipart and the view
  passes no files), so a crafted POST cannot add, remove or reorder photos. To change them, hide the
  piece and list a new one.
- **Delete is refused once a piece has sold** (part 4): its sales are the record of money taken, and
  `Sale.piece` is PROTECT. A piece with no sale deletes as before.
- **Only the creator changes the artists and the shares.** For anyone else `PieceForm` drops the
  Co-artists field, shows the shares read only, and refuses a post that changes either, so no co-artist
  can raise their own share or take the creator off. Their other edits still save.
