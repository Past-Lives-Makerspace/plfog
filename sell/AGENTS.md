# sell: Sell Your Work

Members sell pieces they made from a shelf at Past Lives; a Shopper scans a piece's QR code and buys it. Words: **Piece** and **Shopper** (`CONTEXT.md`).

## Switch and access

- **Switch:** `BillingSettings.piece_sales_enabled`, off by default, on the billing dashboard's Billing Settings tab (not a Manage Features switch). `BillingSettings.piece_sales_on()` reads it in one query and never creates the row.
- **Members' pages:** `hub.view_as.piece_sales_access_required` / `has_piece_sales_access`: while the switch is on, an admin by the actual role or any active member (no per-person grant since #1752). Switch off: nobody, admins included. Anyone else (an account with no member record included) gets 403. A member who stops being active keeps their pieces up and buyable.
- The sidebar entry (`hub.context_processors._sell_nav`) and search (`piece-sales` gate in `core.search.GATES`) follow the same rule.
- A piece is looked up through `Piece.objects.for_artist`, so anyone else gets 404.

## Models (`sell/models.py`)

| Model | Notes |
|---|---|
| `Piece` | `uuid` (permanent public id), `price` (shelf price, at least $1 by validator and `CheckConstraint`), `quantity`, `is_hidden`, `is_draft` (#1679: saved with Save Draft and never posted; always hidden too, so every not hidden filter keeps it off sale). `status` is computed: Draft, else Hidden, else Sold at quantity 0, else Listed. `relist()` clears both flags, so it also posts a draft. |
| `PieceArtist` | One row per artist per piece, the creator first; `share_percent` 1 to 100 of the artists' portion; a piece's rows total 100 (`Piece.check_shares`, run from the form and `Piece.clean`). `save` calls `Member.ensure_artist_slug`. |
| `PiecePhoto` | `sort_order` 0 is the cover; HEIC and large photos normalized on save. |
| `Sale` | Exists only for money taken. piece PROTECT, `price` as charged, `stripe_payment_intent_id` unique, frozen `past_lives_percent`. |
| `SaleArtist` | Each `PieceArtist` share copied when the piece sells. Money splits by these frozen shares, which may be uneven. |

- **Shares:** `Piece.set_artists(co_artists, shares)`. With no shares, an unchanged set keeps its shares and a changed one splits evenly (`Piece.even_split`, remainder to the creator).
- **Co-artists:** `PieceForm` offers `Member.objects.piece_sellers()` (active members and admins, hidden accounts left out) and anyone already an artist on the piece; a posted pk outside that list fails validation.

## Members' pages (`sell/urls.py`, `/sell/`)

`sell:pieces`, `sell:new`, `sell:edit`, `sell:hide`, `sell:relist`, `sell:post`, `sell:delete`, `sell:shop` (`ShopForm`), `sell:label`, `sell:qr`.

- **Drafts** (#1679): New Piece and a draft's Edit end with Save Draft and Post; the pressed button sets a hidden `intent` field (`views.INTENT_FIELD`), never the button's own name, which the busy submit script drops by disabling it. A draft's Edit takes a fresh photo set that replaces the old one (`Piece.replace_photos`); a posted piece's photos are fixed. A draft's menu offers Post (`sell:post`).
- **Print Label** (`piece_label`; `sell:qr` is registered in `tests/download_links_lint_spec.py`): the 3.5 by 2 inch tag, light in both themes, printed alone by `sell.css` `@media print`. Access: the Sell Your Work gate, then `Piece.objects.labels_for` (the piece's artists, or an admin on any piece); anyone else 404. This is the one admin path, because a label is read only.
- **Take-home** (`PieceForm.take_home`) must use the same whole cent rules as `sales.shelf_price_cents` and `split_net`.

## Public pages (classes host, no account)

- **`/p/<uuid>/`** (`sell.public_urls`: `public_views.piece_page`, `buy`, `bought`, `label_sheet`). `Piece.public_url` builds it with `core.urls_util.book_absolute_url`. **Never change this address: labels are printed.** `/p/` is in `PUBLIC_ONLY_PATH_PREFIXES` (members host 302s there) and `LOCKED_OUT_BOOK_PATH_PREFIXES` (a signed in guest still opens it). `noindex`, in no sitemap.
- The page names each artist by `public_name` and nothing else about them. **Yes, buy it** shows only while `Piece.open_for_checkout()`; quantity 0 shows **Sold**.
- **Not for sale** (`sell/public/wrong_piece.html`): **No, this isn't it** (`?wrong=1`) is a 200; an unknown address gets the wrong-piece help and a hidden piece "no longer for sale", both 404 (`_not_for_sale`, also used by `buy` and `label_sheet`). `Piece.objects.on_public_page(token)` decides and accepts malformed ids; a draft reads as an unknown address.
- **Shops** (`sell.shop_urls`): `/shop/` (`past_lives_shop`) and `/shop/<artist>/` (`artist_shop`), 404 while the switch is off, `noindex`, no sitemap. The classes host's topbar and phone drawer link `/shop/` as Shop while the switch is on (`{% shop_open %}`, `sell/templatetags/shop.py`), current on both shop pages (`SHOP_NAV`). `Member.artist_slug` is the address; `Member.shop_visibility` is Listed (own page and `/shop/`), Unlisted (own page only) or Off. Pieces shown: `Piece.objects.for_sale()`.

## Checkout and settling (`sell/sales.py`)

- `buy` opens Checkout only while `Piece.open_for_checkout()` (switch on, not hidden, a copy left), the same rule that shows the button; otherwise no session is made.
- `sales.start_checkout`: `billing.stripe_utils.create_checkout_session` with `hold_only`, `kind=piece_sale`, no `customer_email`, a random idempotency key per press.
- **`sales.settle` is the one money in hand transition.** The webhook (`sell/webhook_handlers.py`) and the return page (`sales.settle_landed`) both call it under the piece's `select_for_update`, calling Stripe inside the lock. A sale already on the PaymentIntent changes nothing. With a copy left the hold is captured and one `Sale` recorded; with none it is released, never charged then refunded. Stripe unreachable raises `SettleUnavailable` (webhook 500 so Stripe retries). A PaymentIntent already charged with no sale is recorded, never refunded.
- **"A copy left" is `quantity > 0` only**: a piece hidden while a Shopper paid still sells to them.
- **Gift code** (#1490 part 8): while the Gift certificates switch is also on, the buy card shows the bill and **Have a gift code?** (`templates/sell/public/_gift_code.html`, refreshed by HTMX on `#piece-buy`). Lookup and misses are class checkout's (`billing.gift_certificates.lookup_code`, keyed by member or address). The code pays first (`sales.plan_with_code`, the $0.50 card floor). Part: Checkout holds the card for the rest, metadata `certificate_id` and `code_cents`; `settle` locks the piece, then the certificate, and a code that no longer holds its part releases the hold (`Outcome.CODE_CHANGED`), never a charge. A hold already charged (a lost commit) takes what the code still holds: the sale stands, Past Lives absorbs the shortfall, and `notices.notify_code_short` sends the Billing Administrators the forced `sell.gift_code_short` email. All: `CodeBuyerForm` asks name and email (both required) and `sales.buy_with_code` records the sale at once with a blank PaymentIntent (unique only when set); the return page reads it from the session. The code's part is a `billing.Credit` SPENT line on `Credit.sale`; `Sale.credit_cents` and `card_cents` split the price.

## Money split

- `BillingSettings.piece_artist_percent` / `piece_pl_percent` (whole percents summing to 100). `Sale.record` freezes the Past Lives percent on the sale; a later change moves no past sale. `sales.past_lives_percent()` is what the next sale freezes.
- **Fixed card fee** (`sales.card_fee_cents`): every sale is split as if Stripe took exactly 2.9% (half up) plus 30 cents. `Sale.split()` takes the fee, then Past Lives its frozen percent (half up), then artists split the rest by `SaleArtist` shares, every artist but the first rounded down, the first taking the odd cents. When Stripe charges more, Past Lives' cut covers it; artists never see a different number.
- **Shelf price** (`sales.shelf_price_cents`, `Piece.set_artist_price`): the artist enters their price before the fee (`PieceForm.price`); the shelf price is the lowest that leaves exactly that. Edit moves the shelf price only when `Piece.artist_price_cents` changes, so an older piece keeps its printed label; the $1 minimum is checked only then.
- **No Sell Your Work copy says "about", "at least", "estimate" or "~".**
- **Gift code paid:** the split is the same as a card sale's (the fixed fee on the full price), so artists get exactly a card sale's share; Past Lives keeps the fee the code's part did not pay. Each share is sent by how the sale was paid (`Payout.transfer_parts`): the card's part from the sale's charge, the code's from its certificate's.
- **Payouts:** a sale is a `billing.payouts.Earning` at once. Each artist's part is a `billing.Payout` with `sale` set (`payout_sale_payee_once`) through `run_payouts`, due 48 hours after payment.
- **Reconciliation** (`billing.reconciliation._piece_line`): one line per sale, artists under `RecipientKind.ARTIST`, Past Lives gets Net less the artists' parts.
- **Refunds** (#1744): made in the Stripe dashboard only. `charge.refunded` (`classes.webhook_handlers`) finds the sale by its PaymentIntent and records a `billing.PaymentRefund` with `sale` set; `Sale` is a `billing.refunds.RefundableSource` (no Shopper email). `Sale.split(refunded_cents)` splits what was kept, so a full refund earns nobody anything: the earnings and Sell Your Work read Refunded at $0, an unsent share becomes Nothing due, a sent one is Not asked (Past Lives covers it). The full refund (`Sale.on_fully_refunded`, once, guarded by `refunded_at`) puts the copy back and the piece back to Draft.
- **Payments** (`payments_panel._piece_rows`): one Paid row per sale, no refund action ("All sales are final"). Visible to admins and Billing Administrators only (`PaymentsScope.restrict("piece")`, `PaymentsScope.piece_sales`); guild leads, staff and instructors see none.

## Notices (`sell/notices.py`)

`Sale.record` enqueues `notify_sold` on the durable queue (`core/tasks.py`) after commit; a released hold or rolled back sale enqueues nothing. Every emit's period is `sale:<pk>:sold`, so a rerun is safe. Each `SaleArtist` with an account gets `sell.piece_sold` (bell, email, push; `templates/sell/emails/piece_sold.html`) with "Your share" from `notices.share_of` (the same number the payout sends) and a pay date of the sale plus `billing.payouts.PAYOUT_DELAY`. Billing Administrators get `sell.piece_sold_admin` on the bell. The Shopper gets `sell.piece_receipt` by email.

## Traps

- **Photos are fixed once listed.** Edit never reads uploads (not multipart, no files passed). To change them, hide the piece and list a new one.
- **Delete is refused once a piece has sold** ("Hide it instead"); `Sale.piece` is PROTECT.
- **Only the creator changes artists and shares.** For anyone else `PieceForm` drops Co-artists, shows shares read only and refuses a post that changes either.

Specs in `tests/sell/`.
