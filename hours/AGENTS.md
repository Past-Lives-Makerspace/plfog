# hours app

One set of hours per person for every kind of thing they give: the time is kept once, and each kind (tours, orientations) ticks it with its own settings. The member-facing name is **My Hours**.

## Models (`hours/models.py`)

| Model | Notes |
|---|---|
| `Hours` | member, date (blank repeats), weekday, cadence / anchor_date / last_of_month, start_time, end_time. Checks: `ck_hours_end_after_start`, `ck_hours_date_weekday`, `ck_hours_dated_no_cadence`. `key` is its `TimeKey`; `Hours.key_of(row)` is a kind row's. `remove()` (`hours.edit.remove_hours`) deletes the tour rows and retires every orientation row. |
| `DayOff` | member, starts_on, ends_on, note; `ck_dayoff_ends_after_start`. One Days Off for every kind. |
| `OrientationsAtOnce` | member (one to one), limit 1 to 10 (`ck_at_once_limit_range`). No row means 1. `OrientationsAtOnce.limits(ids)` reads many in one query. See "Orientations at once" below. |

Kind rows point here: `tours.TourHours.hours` and `membership.OrientationAvailability.hours` (personal rows only). Both are nullable with `on_delete=RESTRICT`: a bare `Hours.delete()` raises while a row ticks the set, but deleting the person still cascades. Do not switch to PROTECT; it would refuse every member deletion with hours.

## Keeping in step (`hours/follow.py`)

`FollowsHours` is mixed into `TourHours` and `OrientationAvailability`; `FollowsDaysOff` into `TourDayOff` and `OrientationDayOff`. Every `save()` and `delete()` runs `Hours.objects.regroup(member_id)` or `DayOff.objects.recopy(member_id)` under `hours.follow.lock_person(member_id)` (`FOR NO KEY UPDATE` on the member row; must run inside `transaction.atomic()`, taken once per transaction).

- `regroup` groups the person's rows by identical `TimeKey`, reusing existing sets, deleting empty ones. It writes only the rows' `hours` key by `update()`: no row's time changes, no slot, window or tour is touched.
- `recopy` makes `DayOff` match: each `TourDayOff` as is, each `OrientationDayOff` as a one day range unless a tour range covers it.
- **Trap:** a queryset `update()`/`delete()` or a cascade skips both; the person's next save puts them right. Migrations run while the previous release serves, so rows written in that window are fixed on the next save.

## Never double booked (`hours/busy.py`)

The one rule for what holds a person's time: a tour they guide holding seats, an orientation slot of theirs holding seats, a session of a class they teach (unless Draft or Cancelled), their Google busy time (`tours.CalendarBusySpan`, only while connected and Google is set up), and a `DayOff` (whole local days). An unbooked tour hour or fixed slot blocks nothing.

- `busy_holds(...)` returns `Hold`s (`source`: `TOUR`, `ORIENTATION`, `CLASS`, `GOOGLE`, `DAY_OFF`), five queries at most; `busy_spans(...)` merges them; `is_busy(...)` asks one time. `busy_q(member, starts_at, ends_at, *, except_slot=None)` is the SQL twin: **change one, change the other.**
- **Tours** (`tours.availability.open_tours`) drop a tour over the guide's busy time with `tours=False` (a guide's own tour keeps selling seats) and, for staff, `google_busy=False`.
- **Orientations**: `OrientationSlot.objects.bookable()` filters `~busy_q(...)`; `ensure_bookable_for` refuses busy time with `BUSY_MESSAGE`; open windows subtract busy spans (`free_intervals_by_block`); a move refuses busy time; generation skips `DayOff` days. A custom request has no orientor until confirmed, so it checks nobody.
- **An open window shares its hours**: orientation rows in a set may overlap other sets' orientation rows; the busy rule alone keeps one person to their Orientations at once. Two tour rows still never overlap.
- **Orientations at once** (#1681): an orientor's other orientation bookings hold their time for another orientation only where the **bookings holding a seat** (`SEAT_HOLDING`, one per member seated, not one per slot) on their uncancelled slots of every kind reach their limit at one moment. `orientation_loads` reads each slot's seats held (`Load`), `crowded(loads, at_least)` sweeps where they reach it. `is_busy(..., own_seats=)` uses `max(limit - own_seats, 1)`: a fixed slot counts its own seats taken, and a slot with nothing else overlapping keeps selling all its own seats whatever the limit. Open windows (`OrientationAvailabilityBlock._occupied_by_block`, read by `_busy_spans` and `free_intervals_by_block`) add the window's carved slots (a bookingless one counts as one) and use the limit. `busy_q` sums every overlapping booking instead of the peak, so a list may hide a staggered time the write path would take, never show one it refuses. With the limit at 1 every path is the one booking rule. Tours keep that rule whatever the limit (`busy_spans` with orientations counted). Set on My Hours' Orientations at Once card (`hours:at_once_save`, `hours/partials/_at_once.html`), shown to anyone `held_owners` names.
- **Days off cancel nothing**: a day off hides unbooked times; every booking stays and is listed by `hours.days_off.still_booked`. Generation retires that day's unbooked generated times only.
- **The person lock**: every booking path takes `lock_person` before it checks (`tour_at` / `open_tour_at(lock=True)` after `lock_bookings`, `request_orientation`, the checkout hold, both open window paths, `_move_locked`), before the equipment and window locks. **Two people's locks in one transaction are always taken lower pk first** (#1856): an orientation booking takes the orientor's and the booking member's (`orientations._lock_people`); a tour booking or hand off learns its guide only by reading, so when the read under the lock picks another guide it lets its locks go (a savepoint) and takes both in order (`tours.availability._person_locked`); an hours row changing its person regroups both in order (`FollowsHours._regroup`). `tests/hours/person_lock_spec.py` checks the order on PostgreSQL.

## My Hours page

`hours:my_hours` (`/hours/`, `templates/hours/my_hours.html`, `static/css/my-hours.css`). No sidebar link.

- **Gate** `hub.view_as.hours_access_required`: actual admins plus whoever `hours.page.hours_people_q` names (tour guides per `tours.models.guide_filter`, guild leads, guild staff, tool staff). Anyone else 403. `limited_guides_see_card` shows a Limited Tour Guide `hours/limited_guide.html` on GET instead (POSTs stay 403).
- `?member=<pk>`: an admin's pick (404 for someone with no page or `Hours`); anyone else naming another person gets 403. A lead reads staff rows and edits only their own. `?week_offset=<n>` moves the week; `?add=YYYY-MM-DD` opens + Add Dates on that day.
- `hours.page.MyHours.for_member(member, week_offset=)` builds it. Kinds take `KIND_CLASSES` colours. The week's blocks are `busy_holds`, never a second rule; `week_grid` lays chips on the hour grid (`components/hour_grid_week.html`, `hours/partials/_hour_grid_day.html`, `hub.hour_grid.lay_lanes`).
- Sections: Every Week, Available On, Days Off, Google Calendar, for an orientor Orientations at Once (`hours/partials/_at_once.html`, posts to `hours:at_once_save`), and for a guide Booking Notice (`tours/partials/_notice.html`, posts to `tours:notice_save`).

## Editing

- **Every kind repeats one way**: `TourHours` and `OrientationAvailability` share cadence and date fields, read through `OrientationAvailability.falls_on` and checked by `OrientationAvailability.repeat_errors`. A dated row keeps its date's weekday and has no cadence.
- **`hours/edit.py`**: `HoursEdit(member, hours, key, tours, orientations)` is one edit of one set (new when `hours` is None) with a `TourOffer` and `OrientationOffer`s. `problems()` returns `{time | tours | offer key: {field: [messages]}}`; `save()` writes kept offers, deletes a tour row ticked off (booked tours stay), pauses an orientation row ticked off (`is_active` off, settings kept), retires a restyled row's old shape (`retire_open_slots`) and generates each touched owner. **Callers hold `lock_person` across `problems()` and the write.** `held_owners(member)` is what Open To offers; `gives_tours(member)` is `guide_filter`.
- **Price for these times** (#1856): `OrientationOffer.terms`, from `hub.forms.add_price_terms_fields` / `clean_price_terms`, shared with both one off forms and both shared hours editors. Any orientation and an orientation with no fixed price take none. The browser posts no disabled control, so a price field missing from the POST is untouched (`hub.forms._AbsentIsUnchanged`), or every autosave would rewrite every such row. Code that rebuilds a saved row's offer must pass `rule.terms`, or the discount is lost (`open_all._as_stored`).
- **Forms** (`hours/forms.py`, `hours/partials/_hours_list.html`): Every Week and Available On are autosaving formsets. `HoursSetForm.clean` builds an `HoursEdit` and lays problems on fields. `HoursSetFormSet` matches rows by posted set id; rows deleted elsewhere are skipped and named under `gone`. `AddDatesForm` is one `HoursEdit` per date, all or nothing. A paused orientation row shows unticked with `PAUSED_HINT`. A row kept from a guild or tool the person has left (#1857) still shows, ticked, with `AWAY_HINT`, so it can be deleted; the week and the row's summary leave it out.
- **Views** (`hours/views.py`): `hours:save` (`list=weekly|dated`), `hours:dates_add`, `hours:open_all`, `hours:at_once_save`, `hours:day_off_save`, `hours:day_off_preview`, `hours:day_off_delete`, all under `hours_access_required`, POST except preview. Each resolves the person through `_target`; each write holds `lock_person` across check and write.
- **Open All Hours To** (`hours/open_all.py`, `hours/partials/_open_all.html`): one `HoursEdit` per set for one kind (`open_all.kinds`); a set already offering it is left alone, a paused row ticks back on, a set with problems is skipped and named in one warning, each owner generates once at the end (`HoursEdit.save(generate=False)`). A kind the person does not give is 403.
- **Days Off** (`hours/days_off.py`, `hours/partials/_day_off_form.html`): `DayOffForm` refuses a past day, a run over a year and a clash with any `DayOff`. A save writes a `tours.TourDayOff` range that `recopy` copies. Nothing is cancelled or emailed. Delete runs `remove_day_off` (the tour range and every orientation day it covers). `days_off_by_member` feeds the Orientation Schedule's "Off ..." line.
- **Google Calendar** (`hours/partials/_google_calendar.html`): Connect, Reconnect and Disconnect through `tours.views.tour_google_*` under `_calendar_access_required` (anyone `has_hours_access`). The Google callback always returns to My Hours (`MY_HOURS` in `tours/views.py`); an admin can only connect their own calendar.

## Doors

Every old hours editor now leads here. `hours.links.to_my_hours` answers the retired routes (`tours.views.tour_hours`, `tour_old_hours_editor`, `hub_guild_orientation_hours_form`, `hub/day_off_views.py`'s `old_days_off`) with My Hours (`?member=` when they named someone else, `HX-Redirect` over HTMX), writing nothing. Shared rows keep their own editors: a guild's Guild Hours card and a tool's Edit Shared Hours modal.

## Specs

`tests/hours/` (one file per area). Browser flows: `tests/e2e/my_hours_*_spec.py`.
