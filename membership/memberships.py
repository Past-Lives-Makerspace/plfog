"""Starting, changing and ending a membership (#1894): the one module behind Manage Memberships.

Every function takes the person's row lock, is safe to run twice, saves through :meth:`Member.save` (so the
Discord, Mailchimp, tour credit and orientation follow-ups of a status change keep happening), queues what changed
for Airtable and writes one Activity Feed row naming who did it. Days are Pacific, the server's own time zone.

Someone set to start later is an upcoming member, waiting on one of two things (#1895): a day, or the orientation tied
to them by an :class:`~membership.models.OrientationStart`, which only a person marking it oriented ends
(:func:`start_oriented`).

Locks are taken in one order everywhere, so no two of these ever wait on each other crosswise: the locks a booking
takes (its own row, or the people, equipment and slot of a new one), then the person's :class:`Member` row, then their
``OrientationStart``. A rollback to a savepoint lets go of what was locked inside it, so lock the person again.

Two dates live on :class:`Member` and only here are they set. ``membership_ends_on`` is the last day of access for
someone still Active. ``membership_starts_on`` is a later first day: until it comes the person stays a guest (or
Former), so they have no access and signing in cannot make them Active. :func:`run_due` acts on both every hour.
Nothing here charges, refunds or emails a bill.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from airtable_sync.config import MEMBERSHIP_FIELDS
from airtable_sync.membership_push import START_TERMS, enqueue_unsent, mark, owed, push_membership
from core.models import SiteActivity
from core.services.guest_account import known_member_for_email, member_for_email
from core.tasks import enqueue_on_commit
from membership.names import is_email, user_name_or_email

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import Member, MembershipPlan, OrientationBooking, OrientationSlot

logger = logging.getLogger(__name__)

_Kind = SiteActivity.Kind

#: What the Activity Feed says for each kind; ``name`` is the member as that feed may name them.
ACTIVITY_HEADLINES: dict[str, str] = {
    _Kind.MEMBERSHIP_ADDED: "Added {name}'s membership",
    _Kind.MEMBERSHIP_EDITED: "Edited {name}'s membership",
    _Kind.MEMBERSHIP_CANCELLED: "Cancelled {name}'s membership",
    _Kind.MEMBERSHIP_CANCEL_UNDONE: "Undid the cancellation of {name}'s membership",
    _Kind.MEMBERSHIP_RESTARTED: "Restarted {name}'s membership",
    _Kind.MEMBERSHIP_START_REMOVED: "Took {name} off the upcoming members",
    _Kind.MEMBERSHIP_STARTED: "{name}'s membership started",
    _Kind.MEMBERSHIP_ENDED: "{name}'s membership ended",
}


class MembershipError(Exception):
    """The change does not fit where the membership stands; the message is for the admin."""


class AlreadyOnFileError(MembershipError):
    """The email belongs to somebody already, so no second person is made."""

    def __init__(self, member: Member) -> None:
        super().__init__(f"{member.staff_label} already uses that email.")
        self.member = member


@dataclass(frozen=True)
class Terms:
    """What someone pays: a plan or none, and their own price (0 is comped, None is the plan's price)."""

    plan: MembershipPlan | None
    own_price: Decimal | None


@dataclass(frozen=True)
class EditValues:
    """What Edit Membership changes, as it stood at one moment. ``starts_on`` is None after an orientation."""

    plan: MembershipPlan | None
    own_price: Decimal | None
    starts_on: date | None
    note: str
    after_orientation: bool = False

    @classmethod
    def of(cls, member: Member) -> EditValues:
        """``member``'s values now; the start date is the one still to come when they are waiting for it."""
        waits = member.waits_for_orientation
        starts_on = None if waits else member.membership_starts_on or member.join_date
        return cls(member.plan, member.own_monthly_price, starts_on, member.notes, waits)


class EditClashError(MembershipError):
    """Somebody else changed the same field while the window was open, so nothing was saved."""

    def __init__(self, clashes: set[str], changed: set[str], current: EditValues) -> None:
        super().__init__("Someone else changed this membership while the window was open.")
        self.clashes = clashes
        self.changed = changed
        self.current = current


def _locked(member: Member) -> Member:
    """``member``'s row, locked for the rest of the transaction and read fresh.

    Locked with no join: PostgreSQL finds no row at all when the plan it joined was changed while this waited.

    Raises:
        MembershipError: They deleted their account, so there is nobody to be a member.
    """
    from membership.models import Member

    row = Member.objects.select_for_update().get(pk=member.pk)
    if row.deleted_at is not None:
        raise MembershipError("This person deleted their account.")
    return row


def _set(member: Member, **values: Any) -> list[str]:
    """Set the fields whose value differs, mark those Airtable holds as owed to it, and name what changed."""
    changed = [name for name, value in values.items() if getattr(member, name) != value]
    for name in changed:
        setattr(member, name, values[name])
    mark(member, [name for name in changed if name in MEMBERSHIP_FIELDS])
    return changed


def _terms_values(member: Member, terms: Terms) -> dict[str, Any]:
    """The fields ``terms`` sets on ``member``; no plan keeps whichever placeholder already holds them."""
    from membership.models import MembershipPlan

    plan = terms.plan
    if plan is None:
        plan = member.membership_plan if member.plan is None else MembershipPlan.objects.no_plan()
    return {"membership_plan": plan, "own_monthly_price": terms.own_price}


def _save(member: Member) -> None:
    """Save through :meth:`Member.save` and queue the one Airtable write, which carries Status with the rest.

    Status is not also pushed on its own: that task never makes a record and would race this one.
    """
    member._skip_airtable_sync = True  # type: ignore[attr-defined]
    try:
        member.save()
    finally:
        del member._skip_airtable_sync  # type: ignore[attr-defined]
    if owed(member):
        enqueue_on_commit(push_membership, member.pk)


def _log(kind: str, member: Member, by: User | None, note: str = "") -> None:
    payload: dict[str, Any] = {"note": note} if note else {}
    if by is None:
        payload["automatic"] = True
    SiteActivity.log(kind, actor=by, target=member, payload=payload)


def _day(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def add(
    *,
    name: str,
    email: str,
    terms: Terms,
    starts_on: date | None,
    by: User,
    slot: OrientationSlot | None = None,
) -> Member:
    """Add a new person and start their membership on ``starts_on``, or after an orientation (see :func:`start`).

    The person is made as a guest first, the way a class booking makes one, so two submits of the same email
    meet on its one account and only one person is made.

    Raises:
        AlreadyOnFileError: The email is somebody's already; start their membership with :func:`start` instead.
        MembershipError: The email's account cannot hold a membership.
        OrientationError: ``slot`` cannot be booked; nobody was made.
    """
    from membership.models import MembershipPlan

    MembershipPlan.objects.no_plan()  # A person needs a plan row to exist before their account does.
    with transaction.atomic():
        try:
            member, is_new = member_for_email(email, name=name)
        except ValueError as exc:
            raise MembershipError("That email belongs to a login with no member record. Ask a Webmaster.") from exc
        if not is_new:
            raise AlreadyOnFileError(member)
        return start(member, starts_on=starts_on, terms=terms, by=by, slot=slot)


def find(email: str) -> Member | None:
    """The person ``email`` belongs to, by any address on file, or None."""
    return known_member_for_email(email)


@transaction.atomic
def start(
    member: Member,
    *,
    starts_on: date | None,
    by: User | None,
    terms: Terms | None = None,
    slot: OrientationSlot | None = None,
    name: str = "",
    oriented_note: str = "",
) -> Member:
    """Start ``member``'s membership: at once when ``starts_on`` has come, else on that day or after an orientation.

    The one way anyone becomes a member here: a new person, a guest, someone who left, someone whose later day
    has come (:func:`run_due`), and an upcoming member marked oriented (#1895).

    Args:
        member: A guest, an invited person or a former member.
        starts_on: Their first day; None waits until an orientation is marked oriented (#1895).
        by: Who did it; None for the hourly job.
        terms: What they pay; None keeps the terms already on them.
        slot: The orientation to book them on and wait for; None leaves it to be booked later.
        name: The name typed for them, kept only when the one on file is just their email, as an invite leaves it.
        oriented_note: Who marked the orientation that starts it now, for the activity row.

    Raises:
        MembershipError: They already have a membership, it is suspended, or an orientation of theirs is tied already.
        OrientationError: ``slot`` cannot be booked.
    """
    booking = _seat(member, slot, by) if slot is not None else None  # Before the row lock, the order bookings take.
    person = _locked(member)
    _refuse_a_second_membership(person)
    _take_name(person, name)
    returning = person.status == person.Status.FORMER
    waiting_already = person.is_upcoming
    before = _start_undo(person)
    if terms is not None:
        _set(person, **_terms_values(person, terms))
        if not person.airtable_record_id:
            # Airtable may hold them under this email with other terms, so these go even when nothing changed here.
            mark(person, START_TERMS)
    person.membership_ends_on = None
    if starts_on is None or starts_on > timezone.localdate():
        _wait(person, starts_on=starts_on, by=by)
        if booking is not None:
            _tie(person, booking)
        if not waiting_already:
            person.membership_undo = before
        if person.status == person.Status.INVITED:
            # The first sign in turns Invited into Active; a guest waits for the day.
            person.status = person.Status.GUEST
        note = "Starts after an orientation." if starts_on is None else f"Starts {_day(starts_on)}."
    else:
        leave_upcoming(person, keep_terms=True)
        _set(person, status=person.Status.ACTIVE, join_date=starts_on, cancellation_date=None)
        if not person.airtable_record_id:
            # Airtable may hold them under this email, with an old Cancellation Date the portal has never read.
            mark(person, ["cancellation_date"])
        note = oriented_note
    _save(person)
    if person.status == person.Status.ACTIVE:
        _give_login(person)
    if by is None or oriented_note:
        kind = _Kind.MEMBERSHIP_STARTED
    else:
        kind = _Kind.MEMBERSHIP_RESTARTED if returning else _Kind.MEMBERSHIP_ADDED
    _log(kind, person, by, note)
    return person


def _seat(member: Member, slot: OrientationSlot, by: User | None) -> OrientationBooking:
    """``member``'s booking on ``slot``: the live one they already hold there, else a new one they are emailed about.

    The emails go once the transaction commits, so a refusal further on tells nobody.
    """
    from membership import orientations

    held = slot.bookings.active().filter(member=member, is_completed=False).first()
    if held is not None:
        return held
    booking = orientations.seat_by_staff(slot, member)
    transaction.on_commit(lambda: orientations.announce_request(booking, actor=by))
    return booking


def _wait(person: Member, *, starts_on: date | None, by: User | None) -> None:
    """Have ``person`` wait for ``starts_on``, or for an orientation when it is None. The caller saves them."""
    from membership.models import OrientationStart

    person.membership_starts_on = starts_on
    if starts_on is not None:
        _forget_orientation(person)
    elif not person.waits_for_orientation:
        OrientationStart.objects.create(member=person, added_by=by)


def _tie(person: Member, booking: OrientationBooking) -> None:
    """Make ``booking`` the orientation that starts ``person``'s membership, unless one already is."""
    waiting = person.orientation_start
    if waiting.live_booking is not None and waiting.live_booking != booking:
        raise MembershipError(f"{person.staff_label} already has an orientation booked.")
    waiting.booking = booking
    waiting.save(update_fields=["booking"])


def _forget_orientation(person: Member) -> None:
    """Stop ``person`` waiting for an orientation; one already booked stays an ordinary booking.

    Takes their row first: a status changed anywhere (:meth:`Member.save`) comes here before it writes that row.
    """
    from membership.models import Member, OrientationStart

    with transaction.atomic():
        list(Member.objects.select_for_update().filter(pk=person.pk).values_list("pk"))
        OrientationStart.objects.filter(member_id=person.pk).delete()
    person._state.fields_cache.pop("orientation_start", None)


def drop_refused_start(booking: OrientationBooking) -> None:
    """Forget the start waiting on ``booking``, which :func:`start_oriented` refused: its rollback let the person go."""
    from membership.models import Member, OrientationStart

    list(Member.objects.select_for_update().filter(pk=booking.member_id).values_list("pk"))
    OrientationStart.objects.filter(booking=booking).delete()


def leave_upcoming(person: Member, *, keep_terms: bool) -> set[str]:
    """Take ``person`` off the upcoming members, in memory but for the orientation tie; the caller saves them.

    Args:
        person: Who.
        keep_terms: Whether the plan and price chosen for the start stay, as they do for someone who is now a
            member. Otherwise theirs from before come back, with only what was owed to Airtable then.

    Returns:
        The fields it may have changed, for a save that names its own.
    """
    if person.membership_undo and not keep_terms:
        _put_back_terms(person)
    person.membership_starts_on = None
    person.membership_undo = {}
    _forget_orientation(person)
    return {"membership_starts_on", "membership_undo", "membership_plan", "own_monthly_price", "airtable_pending"}


@transaction.atomic
def book_orientation(member: Member, *, slot: OrientationSlot, by: User) -> OrientationBooking:
    """Book an upcoming member on ``slot``, whose Mark Oriented then starts their membership (#1895).

    Raises:
        MembershipError: They are not waiting for an orientation, or have one booked already.
        OrientationError: ``slot`` cannot be booked.
    """
    booking = _seat(member, slot, by)
    person = _locked(member)
    if not person.waits_for_orientation:
        raise MembershipError(f"{person.staff_label} is not waiting for an orientation.")
    _tie(person, booking)
    return booking


def tie_if_waiting(booking: OrientationBooking) -> None:
    """Tie a booking staff just made to its person's membership, when they wait for an orientation and have none.

    Runs in the transaction that booked them, under the person lock every booking takes, so of two bookings made
    at once only the first is tied.
    """
    from membership.models import OrientationStart

    waiting = OrientationStart.objects.waiting().select_related("booking").filter(member=booking.member).first()
    if waiting is None or waiting.live_booking is not None:
        return
    waiting.booking = booking
    waiting.save(update_fields=["booking"])


@transaction.atomic
def start_oriented(booking: OrientationBooking, *, by: User) -> Member | None:
    """Start the membership waiting on ``booking``, which ``by`` just marked oriented (#1895).

    Called only by :func:`membership.orientations.mark_oriented`, with the booking's row locked: booking then
    person is the order every road that holds both takes.

    Returns:
        The new member, or None when no membership waits on this booking.

    Raises:
        MembershipError: They cannot start: a member already, suspended, or their account is deleted.
    """
    from membership.models import OrientationStart

    waiting = OrientationStart.objects.filter(booking=booking).select_related("added_by__member")
    if not waiting.exists():
        return None
    person = _locked(booking.member)
    found = waiting.first()
    if found is None:  # Taken off the list, or changed to a date, while this waited for the lock.
        return None
    note = f"Marked oriented by {user_name_or_email(by)}."
    if found.added_by is not None:
        note += f" Added by {user_name_or_email(found.added_by)}."
    started = start(person, starts_on=timezone.localdate(), by=by, oriented_note=note)
    booking.started_membership_at = timezone.now()
    booking.save(update_fields=["started_membership_at"])
    return started


def _take_name(person: Member, name: str) -> None:
    """Give ``person`` the ``name`` an admin typed when all that is on file is their email (#1895)."""
    if name and is_email(person.full_legal_name):
        person.full_legal_name = name


def _refuse_a_second_membership(member: Member) -> None:
    if member.status == member.Status.ACTIVE:
        raise MembershipError(f"{member.staff_label} is already a member.")
    if member.status == member.Status.SUSPENDED:
        raise MembershipError(f"{member.staff_label} is suspended. Change that on Manage Members first.")


def _start_undo(member: Member) -> dict[str, Any]:
    """The terms and their unsent marks as they stand, for :func:`leave_upcoming` to put back."""
    price = member.own_monthly_price
    return {
        "membership_plan": member.membership_plan_id,
        "own_monthly_price": None if price is None else str(price),
        "pending": {name: stamp for name, stamp in member.airtable_pending.items() if name in START_TERMS},
    }


def _give_login(member: Member) -> None:
    """A login for someone who had none: the signal that makes one covers only a member row that is new."""
    from membership.services.provisioning import provision_user_for_member

    provision_user_for_member(member)


def _refuse_a_wrong_start(
    person: Member, *, starts_on: date | None, waits: bool, moved: bool, booking: OrientationBooking | None
) -> None:
    """Refuse an edit whose start does not fit ``person``: see :func:`edit`."""
    if person.is_upcoming:
        if waits:
            return
        if booking is not None:
            raise MembershipError(f"{person.staff_label} starts on a date now. Close this window and open it again.")
        if starts_on is None:
            raise MembershipError("Pick the day this membership starts.")
    elif waits or booking is not None:
        raise MembershipError("This membership has already started.")
    elif moved and starts_on is not None and starts_on > timezone.localdate():
        raise MembershipError("This membership has already started. Pick today or an earlier day.")


#: What each changed field is called in an edit's activity note.
_EDIT_WORDS = {
    "membership_plan": "plan",
    "own_monthly_price": "price",
    "join_date": "start date",
    "membership_starts_on": "start date",
    "orientation": "when it starts",
    "notes": "note",
}


@transaction.atomic
def edit(
    member: Member,
    *,
    terms: Terms,
    starts_on: date | None,
    note: str,
    by: User,
    opened: EditValues | None = None,
    after_orientation: bool = False,
    slot: OrientationSlot | None = None,
) -> Member:
    """Change a membership's plan, own price, start and private note; only what differs is saved and sent.

    An upcoming member may change between a date and an orientation; a date moved to today starts them now.

    Args:
        member: Who to change.
        terms: The plan and own price.
        starts_on: The start date; None after an orientation.
        note: The private note.
        by: Who did it.
        opened: What the window showed when it opened. Only the fields that differ from it are applied, so saving
            a window left open never puts back a value somebody else has changed since. None compares with now.
        after_orientation: An upcoming member starts when an orientation is marked oriented (#1895).
        slot: The orientation to book them on and wait for, with ``after_orientation``.

    Raises:
        EditClashError: Somebody else changed one of the same fields since, to something else.
        MembershipError: A membership that has started cannot be given a later start, one still to come needs
            a date or an orientation, and a person with no membership has none to edit.
        OrientationError: ``slot`` cannot be booked.
    """
    booking = _seat(member, slot, by) if slot is not None else None  # Before the row lock, the order bookings take.
    person = _locked(member)
    upcoming = person.is_upcoming
    if not upcoming and not person.has_membership:
        raise MembershipError(f"{person.staff_label} has no membership to edit.")
    now = EditValues.of(person)
    chosen, had = EditValues(terms.plan, terms.own_price, starts_on, note, after_orientation), opened or now
    touched = {f.name for f in fields(EditValues) if getattr(chosen, f.name) != getattr(had, f.name)}
    clashes = {name for name in touched if getattr(now, name) not in (getattr(had, name), getattr(chosen, name))}
    if clashes:
        raise EditClashError(clashes, touched, now)
    final = {f.name: getattr(chosen if f.name in touched else now, f.name) for f in fields(EditValues)}
    starts_on, terms, waits = final["starts_on"], Terms(final["plan"], final["own_price"]), final["after_orientation"]
    _refuse_a_wrong_start(person, starts_on=starts_on, waits=waits, moved="starts_on" in touched, booking=booking)
    started = {} if upcoming else {"join_date": starts_on}
    changed = _set(person, **{**_terms_values(person, terms), **started, "notes": final["note"]})
    if upcoming and (waits, starts_on) != (now.after_orientation, now.starts_on):
        changed.append("orientation" if waits != now.after_orientation else "membership_starts_on")
        _wait(person, starts_on=starts_on, by=by)
    if booking is not None:
        _tie(person, booking)
    if not changed:
        return person
    _save(person)
    _log(_Kind.MEMBERSHIP_EDITED, person, by, f"Changed: {', '.join(_EDIT_WORDS[name] for name in changed)}.")
    if upcoming and starts_on is not None and starts_on <= timezone.localdate():
        return start(person, starts_on=starts_on, by=by)
    return person


@transaction.atomic
def cancel(member: Member, *, last_day: date, reason: str, by: User) -> Member:
    """End a membership after ``last_day``, the last day with access; today or earlier ends it at once.

    An empty ``reason`` leaves whatever Airtable already has there.

    Raises:
        MembershipError: They have no membership to cancel.
    """
    person = _locked(member)
    if not person.has_membership:
        raise MembershipError(f"{person.staff_label} has no membership to cancel.")
    if person.is_upcoming:
        leave_upcoming(person, keep_terms=False)  # Suspended while waiting: the start goes with the membership.
    before = _reason_before(person)
    _set(person, cancellation_date=last_day, leaving_reason=reason or before)
    if last_day > timezone.localdate():
        person.membership_ends_on = last_day
        person.membership_undo = {"leaving_reason": before, "typed": reason}
    else:
        person.membership_ends_on = None
        person.membership_undo = {}
        _set(person, status=person.Status.FORMER)
    _save(person)
    _log(_Kind.MEMBERSHIP_CANCELLED, person, by, f"Last day {_day(last_day)}.")
    return person


def _reason_before(member: Member) -> str:
    """The reason on file before the cancellation now waiting, if one is and its reason still stands.

    A reason edited in Airtable since then is Airtable's, so it is what is on file.
    """
    if member.membership_ends_on is not None and member.typed_leaving_reason:
        return str(member.membership_undo["leaving_reason"])
    return member.leaving_reason


@transaction.atomic
def undo_cancel(member: Member, *, by: User) -> Member:
    """Keep a membership whose last day is still to come: the last day goes, and the reason is what it was before.

    Raises:
        MembershipError: No cancellation is waiting.
    """
    person = _locked(member)
    if person.membership_ends_on is None:
        raise MembershipError(f"{person.staff_label} has no cancellation to undo.")
    before = _reason_before(person)
    person.membership_ends_on = None
    person.membership_undo = {}
    _set(person, cancellation_date=None, leaving_reason=before)
    _save(person)
    _log(_Kind.MEMBERSHIP_CANCEL_UNDONE, person, by)
    return person


def _put_back_terms(person: Member) -> None:
    """Give ``person`` the plan and price from before a waiting start, with only what was owed to Airtable then."""
    from membership.models import MembershipPlan

    undo, price = person.membership_undo, person.membership_undo["own_monthly_price"]
    plan = MembershipPlan.objects.filter(pk=undo["membership_plan"]).first()
    person.membership_plan = plan or MembershipPlan.objects.no_plan()  # Deleted in Airtable meanwhile: no plan.
    person.own_monthly_price = None if price is None else Decimal(price)
    others = {name: stamp for name, stamp in person.airtable_pending.items() if name not in START_TERMS}
    person.airtable_pending = {**others, **undo["pending"]}


@transaction.atomic
def remove_start(member: Member, *, by: User) -> Member:
    """Take someone off the upcoming members; they stay the guest or former member they were.

    Their plan and price are what they were before, with only what was owed to Airtable then: a cancellation it
    has not received yet is still sent. An orientation already booked stays booked and starts nothing.

    Raises:
        MembershipError: They are not waiting to start.
    """
    person = _locked(member)
    if not person.is_upcoming:
        raise MembershipError(f"{person.staff_label} is not waiting to start.")
    leave_upcoming(person, keep_terms=False)
    _save(person)
    _log(_Kind.MEMBERSHIP_START_REMOVED, person, by)
    return person


@transaction.atomic
def _start_if_due(member: Member, today: date) -> bool:
    person = _locked(member)
    if person.membership_starts_on is None or person.membership_starts_on > today:
        return False
    if person.has_membership:
        # Made Active another way, or suspended while waiting: nothing is left for the calendar to do.
        person.membership_starts_on = None
        person.membership_undo = {}
        _save(person)
        return False
    start(person, starts_on=person.membership_starts_on, by=None)
    return True


@transaction.atomic
def _end_if_due(member: Member, today: date) -> bool:
    person = _locked(member)
    if person.membership_ends_on is None or person.membership_ends_on >= today:
        return False
    _set(person, status=person.Status.FORMER, cancellation_date=person.membership_ends_on)
    person.membership_ends_on = None
    person.membership_undo = {}
    _save(person)
    _log(_Kind.MEMBERSHIP_ENDED, person, None)
    return True


@dataclass(frozen=True)
class DueRun:
    """What one run did."""

    started: int
    ended: int
    unsent: int


def run_due() -> DueRun:
    """Start every membership whose day has come, end every one whose last day has passed, and queue Airtable again.

    One person's failure never holds up the rest: each is its own transaction, and the first error is raised once
    everybody has been tried, so the run still reports failed.
    """
    from membership.models import Member

    today = timezone.localdate()
    people = Member.objects.filter(deleted_at=None)
    errors: list[Exception] = []
    counts = {_start_if_due: 0, _end_if_due: 0}
    for act, due in (
        (_start_if_due, people.filter(membership_starts_on__lte=today)),
        (_end_if_due, people.filter(membership_ends_on__lt=today)),
    ):
        for member in due:
            try:
                counts[act] += act(member, today)
            except Exception as exc:
                logger.exception("Membership dates failed for member pk=%s", member.pk)
                errors.append(exc)
    unsent = enqueue_unsent()
    if errors:
        raise errors[0]
    return DueRun(started=counts[_start_if_due], ended=counts[_end_if_due], unsent=unsent)
