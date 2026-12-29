"""Starting, changing and ending a membership (#1894): the one module behind Manage Memberships.

Every function takes the person's row lock, is safe to run twice, saves through :meth:`Member.save` (so the
Discord, Mailchimp, tour credit and orientation follow-ups of a status change keep happening), queues what changed
for Airtable and writes one Activity Feed row naming who did it. Days are Pacific, the server's own time zone.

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

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import Member, MembershipPlan

logger = logging.getLogger(__name__)

_Kind = SiteActivity.Kind

#: What the Activity Feed says for each kind; ``name`` is the member as that feed may name them.
ACTIVITY_HEADLINES: dict[str, str] = {
    _Kind.MEMBERSHIP_ADDED: "Added {name}'s membership",
    _Kind.MEMBERSHIP_EDITED: "Edited {name}'s membership",
    _Kind.MEMBERSHIP_CANCELLED: "Cancelled {name}'s membership",
    _Kind.MEMBERSHIP_CANCEL_UNDONE: "Undid the cancellation of {name}'s membership",
    _Kind.MEMBERSHIP_RESTARTED: "Restarted {name}'s membership",
    _Kind.MEMBERSHIP_START_REMOVED: "Took {name} off the members starting soon",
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
    """The four things Edit Membership changes, as they stood at one moment."""

    plan: MembershipPlan | None
    own_price: Decimal | None
    starts_on: date | None
    note: str

    @classmethod
    def of(cls, member: Member) -> EditValues:
        """``member``'s values now; the start date is the one still to come when they are waiting for it."""
        return cls(member.plan, member.own_monthly_price, member.membership_starts_on or member.join_date, member.notes)


class EditClashError(MembershipError):
    """Somebody else changed the same field while the window was open, so nothing was saved."""

    def __init__(self, clashes: set[str], changed: set[str], current: EditValues) -> None:
        super().__init__("Someone else changed this membership while the window was open.")
        self.clashes = clashes
        self.changed = changed
        self.current = current


def _locked(member: Member) -> Member:
    """``member``'s row, locked for the rest of the transaction and read fresh.

    Raises:
        MembershipError: They deleted their account, so there is nobody to be a member.
    """
    from membership.models import Member

    row = Member.objects.select_for_update(of=("self",)).select_related("membership_plan").get(pk=member.pk)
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


def add(*, name: str, email: str, terms: Terms, starts_on: date, by: User) -> Member:
    """Add a new person and start their membership on ``starts_on``.

    The person is made as a guest first, the way a class booking makes one, so two submits of the same email
    meet on its one account and only one person is made.

    Raises:
        AlreadyOnFileError: The email is somebody's already; start their membership with :func:`start` instead.
        MembershipError: The email's account cannot hold a membership.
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
        return start(member, starts_on=starts_on, terms=terms, by=by)


def find(email: str) -> Member | None:
    """The person ``email`` belongs to, by any address on file, or None."""
    return known_member_for_email(email)


@transaction.atomic
def start(member: Member, *, starts_on: date, by: User | None, terms: Terms | None = None) -> Member:
    """Start ``member``'s membership: at once when ``starts_on`` has come, else on that day.

    The one way anyone becomes a member here: a new person, a guest, someone who left, someone whose later day
    has come (:func:`run_due`), and an upcoming member marked oriented (#1895).

    Args:
        member: A guest, an invited person or a former member.
        starts_on: Their first day.
        by: Who did it; None for the hourly job.
        terms: What they pay; None keeps the terms already on them.

    Raises:
        MembershipError: They already have a membership, or it is suspended.
    """
    person = _locked(member)
    _refuse_a_second_membership(person)
    returning = person.status == person.Status.FORMER
    waiting_already = person.membership_starts_on is not None
    before = _start_undo(person)
    if terms is not None:
        _set(person, **_terms_values(person, terms))
        if not person.airtable_record_id:
            # Airtable may hold them under this email with other terms, so these go even when nothing changed here.
            mark(person, START_TERMS)
    person.membership_ends_on = None
    if starts_on > timezone.localdate():
        person.membership_starts_on = starts_on
        if not waiting_already:
            person.membership_undo = before
        if person.status == person.Status.INVITED:
            # The first sign in turns Invited into Active; a guest waits for the day.
            person.status = person.Status.GUEST
        note = f"Starts {_day(starts_on)}."
    else:
        person.membership_starts_on = None
        person.membership_undo = {}
        _set(person, status=person.Status.ACTIVE, join_date=starts_on, cancellation_date=None)
        if not person.airtable_record_id:
            # Airtable may hold them under this email, with an old Cancellation Date the portal has never read.
            mark(person, ["cancellation_date"])
        note = ""
    _save(person)
    if person.status == person.Status.ACTIVE:
        _give_login(person)
    if by is None:
        kind = _Kind.MEMBERSHIP_STARTED
    else:
        kind = _Kind.MEMBERSHIP_RESTARTED if returning else _Kind.MEMBERSHIP_ADDED
    _log(kind, person, by, note)
    return person


def _refuse_a_second_membership(member: Member) -> None:
    if member.status == member.Status.ACTIVE:
        raise MembershipError(f"{member.staff_label} is already a member.")
    if member.status == member.Status.SUSPENDED:
        raise MembershipError(f"{member.staff_label} is suspended. Change that on Manage Members first.")


def _start_undo(member: Member) -> dict[str, Any]:
    """The terms and their unsent marks as they stand, for :func:`remove_start` to put back."""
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


#: What each changed field is called in an edit's activity note.
_EDIT_WORDS = {
    "membership_plan": "plan",
    "own_monthly_price": "price",
    "join_date": "start date",
    "membership_starts_on": "start date",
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
) -> Member:
    """Change a membership's plan, own price, start date and private note; only what differs is saved and sent.

    Someone waiting for a later start whose date is moved to today starts now.

    Args:
        member: Who to change.
        terms: The plan and own price.
        starts_on: The start date.
        note: The private note.
        by: Who did it.
        opened: What the window showed when it opened. Only the fields that differ from it are applied, so saving
            a window left open never puts back a value somebody else has changed since. None compares with now.

    Raises:
        EditClashError: Somebody else changed one of the same fields since, to something else.
        MembershipError: A membership that has started cannot be given a later start, one still to come needs
            a date, and a person with no membership has none to edit.
    """
    person = _locked(member)
    upcoming = person.membership_starts_on is not None
    if not upcoming and not person.has_membership:
        raise MembershipError(f"{person.staff_label} has no membership to edit.")
    now = EditValues.of(person)
    chosen, had = EditValues(terms.plan, terms.own_price, starts_on, note), opened or now
    touched = {f.name for f in fields(EditValues) if getattr(chosen, f.name) != getattr(had, f.name)}
    clashes = {name for name in touched if getattr(now, name) not in (getattr(had, name), getattr(chosen, name))}
    if clashes:
        raise EditClashError(clashes, touched, now)
    final = {f.name: getattr(chosen if f.name in touched else now, f.name) for f in fields(EditValues)}
    starts_on, terms = final["starts_on"], Terms(final["plan"], final["own_price"])
    moved = "starts_on" in touched
    if upcoming and starts_on is None:
        raise MembershipError("Pick the day this membership starts.")
    if moved and not upcoming and starts_on is not None and starts_on > timezone.localdate():
        raise MembershipError("This membership has already started. Pick today or an earlier day.")
    started_field = "membership_starts_on" if upcoming else "join_date"
    changed = _set(person, **{**_terms_values(person, terms), started_field: starts_on, "notes": final["note"]})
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
    if person.membership_starts_on is not None:
        _put_back_terms(person)  # Suspended while waiting: the start goes with the membership.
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
    """Take a waiting start off ``person``, with the plan and price from before it and only what was owed then."""
    from membership.models import MembershipPlan

    undo, price = person.membership_undo, person.membership_undo["own_monthly_price"]
    plan = MembershipPlan.objects.filter(pk=undo["membership_plan"]).first()
    person.membership_plan = plan or MembershipPlan.objects.no_plan()  # Deleted in Airtable meanwhile: no plan.
    person.own_monthly_price = None if price is None else Decimal(price)
    others = {name: stamp for name, stamp in person.airtable_pending.items() if name not in START_TERMS}
    person.airtable_pending = {**others, **undo["pending"]}
    person.membership_starts_on = None
    person.membership_undo = {}


@transaction.atomic
def remove_start(member: Member, *, by: User) -> Member:
    """Take someone off the members starting soon; they stay the guest or former member they were.

    Their plan and price are what they were before, with only what was owed to Airtable then: a cancellation it
    has not received yet is still sent.

    Raises:
        MembershipError: They are not waiting to start.
    """
    person = _locked(member)
    if person.membership_starts_on is None:
        raise MembershipError(f"{person.staff_label} is not waiting to start.")
    _put_back_terms(person)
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
