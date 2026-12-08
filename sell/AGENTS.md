# sell: Sell Your Work (#1484)

Members sell pieces they made from a shelf at Past Lives; a Shopper scans a piece's QR code and buys
it. The issue (#1484) is the full design; it ships in seven parts. Words: **Piece** and **Shopper**
(`CONTEXT.md`).

## Part 1 (this code): the listing, no money

- **Switch:** `BillingSettings.piece_sales_enabled`, off by default, on the Billing Settings tab of the
  billing dashboard. Not a Manage Features switch: those start on and gate nothing here.
  `BillingSettings.piece_sales_on()` reads it in one query and never creates the row.
- **Access:** `hub.view_as.piece_sales_access_required` / `has_piece_sales_access`: an active member while
  the switch is on. No admin bypass. Anyone else, an account with no member record included, gets a 403.
  The member test runs first and costs no query.
- **Sidebar:** the Sell Your Work entry (`hub.context_processors._sell_nav`, lazy, and
  `hub/partials/_sidebar_sell_link.html`) follows the same rule, so it is gone for everyone while the
  switch is off. Search lists `sell.your-work` through the `piece-sales` gate in `core.search.GATES`.
- **Models:** `Piece` (`uuid` is the permanent random id for the future `/p/<uuid>/`; price at least $1 by
  validator and `CheckConstraint`; `quantity`; `is_hidden`), `PieceArtist` (one row per artist, the creator's
  first, with `share_percent`: a whole percent of the artists' portion of a sale, 1 to 100 by check
  constraint, one row per member per piece; a piece's rows total 100 by `Piece.check_shares`, run from the
  form and `Piece.clean`) and `PiecePhoto` (`sort_order` 0 is the cover; HEIC and large photos are
  normalized on save). `Piece.status` is read, not stored: Hidden, else Sold at quantity 0, else Listed.
  What Past Lives or a guild takes from a sale is not modelled; that split is still Felix's call.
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
  artist. No buy control: part 4 adds **Yes, buy it** behind the switch. Quantity 0 shows **Sold** in place
  of the question.
- **Wrong-piece help** (`sell/public/wrong_piece.html`, the Support email from Site Settings): **No, this
  isn't it** (`?wrong=1`, 200), a hidden piece and an address no piece has (404) read the same, so a hidden
  piece gives nothing away. `Piece.objects.on_public_page(token)` decides, and takes a malformed id too.
- `noindex`, and no sitemap lists it.

## Traps

- **Photos are fixed once listed.** Edit never reads uploads (the form is not multipart and the view
  passes no files), so a crafted POST cannot add, remove or reorder photos. To change them, hide the
  piece and list a new one.
- **Delete is plain in part 1**, because nothing is sold yet (FRONTEND: anything a person makes, they can
  delete). Part 4 adds sales; a piece with a sale must not be deleted then.
- **Only the creator changes the artists and the shares.** For anyone else `PieceForm` drops the
  Co-artists field, shows the shares read only, and refuses a post that changes either, so no co-artist
  can raise their own share or take the creator off. Their other edits still save.
