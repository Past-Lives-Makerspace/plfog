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

A report page per `FRONTEND.md` "Report Pages", reading the numbers recorded on bookings in part 1.
