# #1856: discounted orientation times, first orientation discount, discount report

The issue holds the acceptance criteria; this file holds the design. Three PRs in order. Only part 3
closes the issue.

## Part 1: discounted times

**The discount belongs to the time, not to a second orientation.** The orientation type stays the same, so
equipment unlocks, "oriented for", the duplicate guard, descriptions and emails need no change.

### Data

- `OrientationAvailability`, `OrientationAvailabilityBlock` and `OrientationSlot` each carry the same
  terms: a kind (regular, sliding scale, percent off), the percent (1 to 99), and the sliding scale
  minimum and suggested amount in cents. Share them through one abstract model.
- `OrientationBooking` records, at creation, the regular price in cents, the discount kind and the
  percent. The regular price is null on rows from before this change, meaning unknown, never "no discount".
- Every new column has a `db_default` (or is nullable), because migrate runs while the old release serves.
- Additive migration, no backfill. Database checks keep a kind and its numbers consistent.

### One pricing rule

One method answers what a member pays for an orientation type at a time (a slot, a window, or a custom
time with none). The card, the confirm step, both view roads and `start_orientation_checkout` all ask it.
No template or view works out a percentage.

- Terms count only while the type has a fixed price above $0 (`is_paid`). If the type later becomes free or
  sliding scale, the type's own rule wins and the stored terms are ignored.
- Percent off rounds to a whole cent and never goes under $1, nor above the regular price.
- A sliding scale time follows the type level rules already in `checkout_amount_cents`: minimum $0 or at
  least $1, suggestion at least the minimum and at least $1, at most $500, $0 books as a free request.
- A custom time request pays the regular price.

### How terms travel

- Generation copies a row's terms onto its slots and open windows. A segment carved from a window copies
  the window's. Changing a row's terms updates its future generated slots and windows, booked or not:
  existing bookings and open checkouts keep what they were quoted, because the booking holds its own numbers.
- A row for "Any orientation" carries no terms, and the form does not offer them.
- Staff moving a booking (#853) keeps the booking's amount and recorded discount, whatever the new time costs.
- A member changing their own time (#1738) is offered only times with the same terms as the time they hold,
  and the server refuses a crafted POST for any other, on the ask and again on the Orientor's confirm.

### Bills

`billing.orientation_bills.send_bill` records the type's regular price. An amount below it is recorded as a
discount of kind "bill". A bill at or above it, or for a type with no fixed price, is not a discount.

### Screens

- My Hours, both hours editors that still exist, and both Add a Time forms (guild and equipment) get
  **Price for these times**: Regular price, Sliding scale, Percent off. Only the picked option's fields show,
  and the control shows only when the picked orientation has a fixed price above $0. Errors come from the form.
  An Orientor may set it on any hours or time they may already edit; no new permission.
- Members see discounted times in the orientation's own card, with a chip on the time ("50% off, $25" or
  "Sliding scale, $25 suggested"). The confirm step shows the regular price and what they pay.
  Also check the calendar, the info page, the slot picker for staff, and the open window start form.
- "Donation based" and "Donation, $X suggested" read "Sliding scale" and "Sliding scale, $X suggested" on
  orientations. "Pay what you can" stays. Equipment keeps its wording. Do not touch `membership/help_content.py`.

## Part 2: first orientation discount

Part 1 is live (#1861). `OrientationType.price_at(time)` is the one pricing rule; this part gives it a member.

### Data

- `OrientationType` gains a percent (1 to 99, null for none) and who counts as first-time: new to this
  guild (default) or new to Past Lives. Database check on the percent. Every column nullable or `db_default`.
- `DiscountKind` gains a first orientation kind. A booking records it with its percent, like percent off.
  The booking check constraint admits it.

### Who is new

One method answers it, read for many orientations at once in a fixed number of queries.

- New to this guild: no completed orientation (booked, billed or recorded by hand) and no live booking
  (requested, confirmed or checkout hold) with that guild, its equipment included. Equipment with no guild
  counts only its own orientations.
- New to Past Lives: the same, with any guild or equipment.
- Cancelled, declined and no-show bookings do not count.

### Pricing

- `price_at` takes the member. A new member pays the percent off at a regular time and at a custom time.
  A discounted time keeps its own price and never stacks, even when the first orientation percent is larger.
- It needs a fixed price above $0. The $1 floor and the "comes to the regular price, so not a discount" rule
  are part 1's.
- Every road that shows or charges a price for a member passes the member. Prices with no booking member in
  hand (flyers, staff schedule lines, the regular price a bill compares with) stay without one.
- Eligibility is read again under a lock on the booking member, taken with the Orientor's lock in one fixed
  order, so two tabs, or two orientations at once, never both get it. A member whose eligibility changed since
  the page was drawn gets part 1's "price just changed" refusal, custom requests included.
- A member moving their own booking: one made with the first orientation discount moves among regular times,
  and keeps its amount. A booking at the regular price never gains the discount by moving.
- Staff adding a member for free, and Send a bill, do not use or record this discount.

### Screens

- The orientation editor (guild and equipment), beside Price: **First orientation discount** (percent) and,
  once a percent is set, **Who gets it**: New to this guild, New to Past Lives. Hidden with no fixed price.
  Equipment with no guild says New to this equipment for the first choice.
- Only a member who qualifies sees it: a chip beside the regular price on the card, guild page and equipment
  page, and the confirm step's line, for example "The regular price is $50. Your first Tech Guild orientation
  is 50% off, so you pay $25." Custom time forms show it too. Nobody else is shown a discount they cannot use.

## Part 3: discount report

Parts 1 (#1861) and 2 (#1875) are live. Every booking since then holds `regular_price_cents`, `discount_kind`
and `discount_percent`. This part reads them, closes the issue and deletes this file.

### What counts as a discount given

One queryset answers it, and the page, CSV and print all read it.

- The booking has a discount kind (sliding scale time, percent off time, first orientation, bill), and the
  regular price it was recorded with. Bookings from before discounts were recorded never appear.
- Paid: money in hand and not refunded in full. A checkout, a card hold not yet charged, and a bill still
  unpaid or cancelled do not count. One refunded in part counts, with what was paid before the refund.
- Or $0 on a sliding scale: confirmed or completed, not cancelled, declined or a no-show.
- Discount = regular price less amount paid, never below $0 (a member may choose to pay more on a sliding scale).
- Its day is `money_at` for a paid one, the day finance files it under, and the day it was confirmed at $0.

### A recording gap to close first

A member staff seat by hand pays nothing, yet at a discounted time the booking records that time's discount, so
at a sliding scale time it looks the same as a member who chose $0. A seat added by staff records the regular
price and no discount. The member can still change their own time as they can today. No production booking has
recorded a discount yet, so nothing needs a backfill; check again before relying on that.

### Page

FRONTEND.md "Report Pages", from the shared pieces. Kiln Reports is the reference; what both pages need (period
form and bar, delta, tiles, split, ranked list, icons) moves to a shared home instead of being copied, and Kiln
Reports renders as before.

- A **Discounts** tab on Orientations, after Bookings, at its own URL. Shown to, and open to, whoever has bookings
  to run there: admins see every guild, guild leads and staff their guilds with their equipment, equipment
  managers their equipment. The scope is `manageable_orientation_bookings`, preview honoured. Anyone else gets a 403.
- Period bar: Month or From and To, opening on this month. Beside it, filters for guild (equipment with no guild
  by its own name; hidden when the viewer has one) and discount type. Filters and period travel together through
  every link, the CSV and print.
- Tiles, each against the period before: Discounts Given (dollars), Discounted Bookings, Paid.
- A split bar by discount type. Ranked lists: by guild, and by orientation. When the period covers more than one
  month, a table by month.
- Every booking in a house table: date, member, orientation and guild, discount type (with its percent), regular
  price, paid, discount. Paginated, sortable, and a member's name links where the Bookings tab links it.
- Empty state that says there were none, for the filters chosen.
- CSV: one row a booking with the same columns plus Guild and Status. Print: totals and lists, then the bookings.
- Money sums are done in the database, in a fixed number of queries.
