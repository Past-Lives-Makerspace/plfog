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
- **Models:** `Piece` (`uuid` is the permanent random id for the future `/p/<uuid>/`; `created_by` plus
  `co_artists` are its artists; price at least $1 by validator and `CheckConstraint`; `quantity`;
  `is_hidden`) and `PiecePhoto` (`sort_order` 0 is the cover; HEIC and large photos are normalized on save).
  `Piece.status` is read, not stored: Hidden, else Sold at quantity 0, else Listed.
- **Pages** (`views.py`, `/sell/`): the list; New Piece (photos through `components/gallery_manager.html`'s
  create mode, so a photo can be removed before Save); Edit (every field but the photos); Hide (behind a
  confirm), Relist and Delete (behind a confirm; photos go with it). A piece is looked up through `Piece.objects.for_artist`, so anyone else gets a 404.
- **Admin:** `PieceAdmin` with a Hide action. An artist may relist a piece an admin hid (part 1 only).

## Traps

- **Photos are fixed once listed.** Edit never reads uploads (the form is not multipart and the view
  passes no files), so a crafted POST cannot add, remove or reorder photos. To change them, hide the
  piece and list a new one.
- **Delete is plain in part 1**, because nothing is sold yet (FRONTEND: anything a person makes, they can
  delete). Part 4 adds sales; a piece with a sale must not be deleted then.
- **The creator is not a co-artist row.** That is what keeps them from being removed; never add them to
  `co_artists`.
